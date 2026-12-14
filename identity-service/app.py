"""
Servicio de Identidad (Opción A: JWT propio firmado con RS256).

Endpoints:
  POST /auth/login                -> valida credenciales y emite un JWT RS256
  GET  /auth/verify               -> valida el JWT del encabezado Authorization: Bearer <token>
  GET  /.well-known/jwks.json     -> llave pública (JWKS) para que otros servicios validen la firma
  GET  /health                    -> estado del servicio
  GET  /metrics                   -> métricas en formato Prometheus
"""
import base64
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask, g, jsonify, request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from werkzeug.security import check_password_hash, generate_password_hash

SERVICE = "identity-service"
ISSUER = os.getenv("JWT_ISSUER", "fintech-identity")
AUDIENCE = os.getenv("JWT_AUDIENCE", "fintech-transactions-api")
EXP_SECONDS = int(os.getenv("JWT_EXP_SECONDS", "300"))
KEYS_DIR = Path(os.getenv("JWT_KEYS_DIR", "/keys"))
KID = "fintech-rs256-1"

logging.basicConfig(level=logging.INFO, format='{"ts":"%(asctime)s","level":"%(levelname)s","service":"' + SERVICE + '","msg":"%(message)s"}')
log = logging.getLogger(SERVICE)

app = Flask(__name__)

# ---------------------------------------------------------------- métricas
HTTP_REQUESTS = Counter("http_requests_total", "Peticiones HTTP", ["service", "method", "endpoint", "status"])
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds", "Latencia HTTP", ["service", "endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10),
)
LOGIN_ATTEMPTS = Counter("auth_login_attempts_total", "Intentos de login", ["service", "result"])

# Se inicializan en 0 las series que usan las alertas para que increase() detecte el primer error.
for status in ("200", "401", "403", "500"):
    HTTP_REQUESTS.labels(SERVICE, "POST", "/auth/login", status)
    HTTP_REQUESTS.labels(SERVICE, "GET", "/auth/verify", status)
for result in ("success", "invalid_credentials"):
    LOGIN_ATTEMPTS.labels(SERVICE, result)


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


# ---------------------------------------------------------------- llaves RS256
def _load_or_create_keys():
    KEYS_DIR.mkdir(parents=True, exist_ok=True)
    priv_path = KEYS_DIR / "jwt_private.pem"
    pub_path = KEYS_DIR / "jwt_public.pem"
    if not priv_path.exists():
        log.info("Generando par de llaves RSA 2048 para RS256")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        priv_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        pub_path.write_bytes(key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        os.chmod(priv_path, 0o600)
    private_key = serialization.load_pem_private_key(priv_path.read_bytes(), password=None)
    return private_key, private_key.public_key()


PRIVATE_KEY, PUBLIC_KEY = _load_or_create_keys()


def _b64url_uint(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


JWKS = {"keys": [{
    "kty": "RSA", "use": "sig", "alg": "RS256", "kid": KID,
    "n": _b64url_uint(PUBLIC_KEY.public_numbers().n),
    "e": _b64url_uint(PUBLIC_KEY.public_numbers().e),
}]}

# ---------------------------------------------------------------- usuarios demo
# Las contraseñas se leen del entorno (.env) y se guardan solo como hash.
USERS = {
    "admin": {"password": generate_password_hash(os.getenv("DEMO_ADMIN_PASSWORD", "Admin2026!")), "role": "admin",
              "name": "Administrador Fintech"},
    "cliente": {"password": generate_password_hash(os.getenv("DEMO_CLIENT_PASSWORD", "Cliente2026!")), "role": "cliente",
                "name": "Cliente Demo"},
}


def _unauthorized(message, status=401):
    resp = jsonify({"error": "unauthorized" if status == 401 else "forbidden", "message": message})
    resp.status_code = status
    if status == 401:
        resp.headers["WWW-Authenticate"] = 'Bearer realm="fintech", error="invalid_token"'
    return resp


# ---------------------------------------------------------------- endpoints
@app.post("/auth/login")
def login():
    body = request.get_json(silent=True) or {}
    username, password = body.get("username", ""), body.get("password", "")
    user = USERS.get(username)
    if not user or not check_password_hash(user["password"], password):
        LOGIN_ATTEMPTS.labels(SERVICE, "invalid_credentials").inc()
        log.warning(f"login fallido usuario={username!s:.30} ip={request.remote_addr}")
        return _unauthorized("Credenciales inválidas")

    # expires_in opcional (1..EXP_SECONDS) para demostrar tokens expirados en la simulación.
    try:
        ttl = max(1, min(int(body.get("expires_in", EXP_SECONDS)), EXP_SECONDS))
    except (TypeError, ValueError):
        ttl = EXP_SECONDS
    now = datetime.now(timezone.utc)
    claims = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": username, "name": user["name"], "role": user["role"],
        "iat": now, "nbf": now, "exp": now + timedelta(seconds=ttl), "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(claims, PRIVATE_KEY, algorithm="RS256", headers={"kid": KID})
    LOGIN_ATTEMPTS.labels(SERVICE, "success").inc()
    log.info(f"login exitoso usuario={username} rol={user['role']}")
    return jsonify({"access_token": token, "token_type": "Bearer", "expires_in": ttl, "role": user["role"]})


@app.get("/auth/verify")
def verify():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return _unauthorized("Falta el encabezado Authorization: Bearer <token>")
    try:
        claims = jwt.decode(header[7:], PUBLIC_KEY, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER,
                            options={"require": ["exp", "iat", "sub", "role"]})
    except jwt.ExpiredSignatureError:
        return _unauthorized("Token expirado")
    except jwt.InvalidTokenError as exc:
        return _unauthorized(f"Token inválido: {exc}")
    return jsonify({"valid": True, "claims": claims})


@app.get("/.well-known/jwks.json")
def jwks():
    return jsonify(JWKS)


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": SERVICE})


@app.get("/metrics")
def metrics():
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5001")))
