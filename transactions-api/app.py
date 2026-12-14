"""
API de Transacciones (microservicio de negocio) protegida con JWT RS256.

La firma de cada token se valida con la llave pública que publica el Servicio de
Identidad en su endpoint JWKS (/.well-known/jwks.json), igual que se haría con Cognito.

Endpoints (todos exigen Authorization: Bearer <token>):
  GET  /api/pagos            -> lista pagos            (roles: admin, cliente)
  POST /api/pagos            -> registra un pago       (roles: admin, cliente)
  GET  /api/admin/reportes   -> reporte consolidado    (rol: admin; cliente recibe 403)
  GET  /api/error            -> fallo simulado 500     (roles: admin, cliente)
  GET  /api/lento            -> respuesta lenta        (roles: admin, cliente) para probar latencia p95
Públicos: /health, /metrics
"""
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

import jwt
from flask import Flask, g, jsonify, request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

SERVICE = "transactions-api"
ISSUER = os.getenv("JWT_ISSUER", "fintech-identity")
AUDIENCE = os.getenv("JWT_AUDIENCE", "fintech-transactions-api")
JWKS_URL = os.getenv("JWKS_URL", "http://identity-service:5001/.well-known/jwks.json")

logging.basicConfig(level=logging.INFO, format='{"ts":"%(asctime)s","level":"%(levelname)s","service":"' + SERVICE + '","msg":"%(message)s"}')
log = logging.getLogger(SERVICE)

app = Flask(__name__)
jwks_client = jwt.PyJWKClient(JWKS_URL, cache_keys=True, lifespan=300)

# ---------------------------------------------------------------- métricas
HTTP_REQUESTS = Counter("http_requests_total", "Peticiones HTTP", ["service", "method", "endpoint", "status"])
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds", "Latencia HTTP", ["service", "endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10),
)
AUTH_FAILURES = Counter("auth_token_rejections_total", "Tokens rechazados", ["service", "reason"])
PAYMENTS = Counter("pagos_registrados_total", "Pagos registrados", ["service"])

for ep in ("/api/pagos", "/api/error", "/api/admin/reportes", "/api/lento"):
    for status in ("200", "401", "403", "500"):
        HTTP_REQUESTS.labels(SERVICE, "GET", ep, status)
for reason in ("missing", "expired", "invalid_signature", "invalid", "forbidden_role"):
    AUTH_FAILURES.labels(SERVICE, reason)


@app.before_request
def _start_timer():
    g.start = time.perf_counter()


@app.after_request
def _record_metrics(response):
    endpoint = request.url_rule.rule if request.url_rule else "unmatched"
    if endpoint != "/metrics":
        HTTP_REQUESTS.labels(SERVICE, request.method, endpoint, str(response.status_code)).inc()
        HTTP_LATENCY.labels(SERVICE, endpoint).observe(time.perf_counter() - g.start)
    return response


# ---------------------------------------------------------------- seguridad
def _deny(status, reason, message):
    AUTH_FAILURES.labels(SERVICE, reason).inc()
    log.warning(f"acceso denegado status={status} motivo={reason} ip={request.remote_addr} ruta={request.path}")
    resp = jsonify({"error": "unauthorized" if status == 401 else "forbidden", "reason": reason, "message": message})
    resp.status_code = status
    if status == 401:
        resp.headers["WWW-Authenticate"] = 'Bearer realm="fintech", error="invalid_token"'
    return resp


def require_jwt(*roles):
    """Valida firma RS256 (JWKS), exp, iss, aud y el rol del usuario."""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            header = request.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return _deny(401, "missing", "Falta el encabezado Authorization: Bearer <token>")
            token = header[7:]
            try:
                signing_key = jwks_client.get_signing_key_from_jwt(token).key
                claims = jwt.decode(token, signing_key, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER,
                                    options={"require": ["exp", "iat", "sub", "role"]})
            except jwt.ExpiredSignatureError:
                return _deny(401, "expired", "Token expirado")
            except jwt.InvalidSignatureError:
                return _deny(401, "invalid_signature", "Firma del token inválida (token alterado)")
            except (jwt.InvalidTokenError, jwt.PyJWKClientError) as exc:
                return _deny(401, "invalid", f"Token inválido: {exc}")
            if roles and claims.get("role") not in roles:
                return _deny(403, "forbidden_role", f"El rol '{claims.get('role')}' no tiene permiso; se requiere {list(roles)}")
            g.user = claims
            return fn(*args, **kwargs)
        return wrapper
    return decorator


# ---------------------------------------------------------------- negocio (en memoria)
PAGOS = []


@app.get("/api/pagos")
@require_jwt("admin", "cliente")
def listar_pagos():
    visibles = PAGOS if g.user["role"] == "admin" else [p for p in PAGOS if p["usuario"] == g.user["sub"]]
    return jsonify({"usuario": g.user["sub"], "rol": g.user["role"], "total": len(visibles), "pagos": visibles})


@app.post("/api/pagos")
@require_jwt("admin", "cliente")
def crear_pago():
    body = request.get_json(silent=True) or {}
    try:
        monto = round(float(body.get("monto")), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "bad_request", "message": "monto numérico requerido"}), 400
    if monto <= 0 or not body.get("destino"):
        return jsonify({"error": "bad_request", "message": "monto > 0 y destino son obligatorios"}), 400
    pago = {"id": str(uuid.uuid4()), "usuario": g.user["sub"], "monto": monto, "destino": str(body["destino"])[:64],
            "moneda": "USD", "estado": "APROBADO", "fecha": datetime.now(timezone.utc).isoformat()}
    PAGOS.append(pago)
    PAYMENTS.labels(SERVICE).inc()
    log.info(f"pago registrado id={pago['id']} usuario={pago['usuario']} monto={monto}")
    return jsonify(pago), 201


@app.get("/api/admin/reportes")
@require_jwt("admin")
def reporte_admin():
    return jsonify({"pagos": len(PAGOS), "monto_total": round(sum(p["monto"] for p in PAGOS), 2)})


@app.get("/api/error")
@require_jwt("admin", "cliente")
def error_simulado():
    log.error("fallo simulado en el procesador de pagos (HTTP 500)")
    return jsonify({"error": "internal_error", "message": "Fallo simulado del procesador de pagos"}), 500


@app.get("/api/lento")
@require_jwt("admin", "cliente")
def lento():
    try:
        segundos = min(max(float(request.args.get("segundos", 3)), 0), 5)
    except ValueError:
        return jsonify({"error": "bad_request", "message": "segundos debe ser numérico (0 a 5)"}), 400
    time.sleep(segundos)
    return jsonify({"message": f"respuesta tras {segundos}s"})


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": SERVICE})


@app.get("/metrics")
def metrics():
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5002")))
