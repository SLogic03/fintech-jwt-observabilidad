#!/usr/bin/env python3
"""
Simulación de incidentes (Fase 4). Solo usa la librería estándar de Python.

Escenarios:
  normal     -> login, obtención del JWT, verify y consumo válido (200/201) de la API protegida
  seguridad  -> 15 logins con credenciales incorrectas + JWT alterado + JWT expirado + rol sin permiso (401/403)
                => dispara la Alerta 2 (Seguridad) en Grafana -> Telegram
  operativo  -> invocación repetida de /api/error (HTTP 500)
                => dispara la Alerta 1 (Disponibilidad) -> Telegram (FIRING) y luego RESOLVED
  latencia   -> (extra) peticiones lentas para superar p95 > 2 s => Alerta 3
  todo       -> normal + seguridad + operativo y espera a que Grafana marque RESOLVED

Uso:
  python scripts/simular_incidentes.py todo
  python scripts/simular_incidentes.py seguridad --no-esperar
Variables opcionales: IDENTITY_URL, API_URL, GRAFANA_URL (por defecto localhost).
"""
import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env():
    env = {}
    for name in (".env", ".env.example"):
        path = ROOT / name
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    env.setdefault(k.strip(), v.strip())
    env.update({k: v for k, v in os.environ.items() if k in env or k.endswith("_URL")})
    return env


ENV = load_env()
IDENTITY = ENV.get("IDENTITY_URL", "http://localhost:5001")
API = ENV.get("API_URL", "http://localhost:5002")
GRAFANA = ENV.get("GRAFANA_URL", "http://localhost:3000")

C = {"g": "\033[92m", "r": "\033[91m", "y": "\033[93m", "c": "\033[96m", "b": "\033[1m", "x": "\033[0m"}
if os.name == "nt":
    os.system("")  # habilita colores ANSI en la consola de Windows
try:
    sys.stdout.reconfigure(encoding="utf-8")
except AttributeError:
    pass


def ts():
    return datetime.now().strftime("%H:%M:%S")


def title(text):
    print(f"\n{C['b']}{C['c']}{'=' * 78}\n[{ts()}] {text}\n{'=' * 78}{C['x']}")


def http(method, url, body=None, token=None, auth=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if auth:
        headers["Authorization"] = "Basic " + base64.b64encode(auth.encode()).decode()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read() or b"{}")
        except json.JSONDecodeError:
            return err.code, {}


def show(label, status, payload=None, expected=None):
    color = C["g"] if status < 400 else (C["y"] if status < 500 else C["r"])
    mark = ""
    if expected is not None:
        mark = f" {C['g']}✔ esperado{C['x']}" if status == expected else f" {C['r']}✘ se esperaba {expected}{C['x']}"
    detail = ""
    if payload:
        detail = payload.get("message") or payload.get("reason") or ""
    print(f"  [{ts()}] {label:<52} -> {color}{status}{C['x']}{mark} {detail}")


def login(user, password, **extra):
    return http("POST", f"{IDENTITY}/auth/login", {"username": user, "password": password, **extra})


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# ---------------------------------------------------------------- escenarios
def escenario_normal():
    title("ESCENARIO 1 - Flujo normal: login -> JWT -> consumo válido de la API")
    st, body = login("cliente", ENV["DEMO_CLIENT_PASSWORD"])
    show("POST /auth/login (cliente)", st, None, 200)
    token = body["access_token"]
    header, payload, _ = token.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)
    print(f"     header : {base64.urlsafe_b64decode(pad(header)).decode()}")
    print(f"     payload: {base64.urlsafe_b64decode(pad(payload)).decode()}")
    st, body = http("GET", f"{IDENTITY}/auth/verify", token=token)
    show("GET /auth/verify (token válido)", st, None, 200)
    st, body = http("POST", f"{API}/api/pagos", {"monto": 125.50, "destino": "EC-PICHINCHA-001"}, token=token)
    show("POST /api/pagos (registrar pago)", st, None, 201)
    st, body = http("GET", f"{API}/api/pagos", token=token)
    show(f"GET /api/pagos ({body.get('total')} pagos del cliente)", st, None, 200)
    st, body = login("admin", ENV["DEMO_ADMIN_PASSWORD"])
    show("POST /auth/login (admin)", st, None, 200)
    st, body = http("GET", f"{API}/api/admin/reportes", token=body["access_token"])
    show("GET /api/admin/reportes (rol admin)", st, None, 200)
    return token


def escenario_seguridad(token_cliente):
    title("ESCENARIO 2 - Incidente de seguridad: fuerza bruta + tokens manipulados (401/403)")
    print(f"{C['y']}  15 intentos seguidos de login con contraseña incorrecta (usuario admin){C['x']}")
    for i in range(1, 16):
        st, body = login("admin", f"password-falsa-{i}")
        show(f"POST /auth/login intento #{i:02d}", st, body, 401)
    print(f"{C['y']}  Tokens inválidos contra la API protegida{C['x']}")
    st, body = http("GET", f"{API}/api/pagos")
    show("GET /api/pagos sin token", st, body, 401)
    header, payload, sig = token_cliente.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["role"] = "admin"  # escalamiento de privilegios: se altera el claim sin poder re-firmar
    tampered = f"{header}.{b64url(json.dumps(claims).encode())}.{sig}"
    st, body = http("GET", f"{API}/api/admin/reportes", token=tampered)
    show("JWT alterado (role=admin, firma original)", st, body, 401)
    none_header = b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    none_token = f"{none_header}.{b64url(json.dumps(claims).encode())}."
    st, body = http("GET", f"{API}/api/pagos", token=none_token)
    show("JWT con alg=none (sin firma)", st, body, 401)
    st, body = login("cliente", ENV["DEMO_CLIENT_PASSWORD"], expires_in=1)
    short = body["access_token"]
    time.sleep(2.2)
    st, body = http("GET", f"{API}/api/pagos", token=short)
    show("JWT expirado (exp = 1 s, usado a los 2 s)", st, body, 401)
    st, body = http("GET", f"{API}/api/admin/reportes", token=token_cliente)
    show("Rol cliente en endpoint de admin", st, body, 403)


def escenario_operativo(token, veces=10):
    title(f"ESCENARIO 3 - Incidente operativo: {veces} invocaciones a /api/error (HTTP 500)")
    for i in range(1, veces + 1):
        st, body = http("GET", f"{API}/api/error", token=token)
        show(f"GET /api/error #{i:02d}", st, body, 500)
        time.sleep(0.3)


def escenario_latencia(token, veces=8):
    title(f"ESCENARIO EXTRA - Degradación: {veces} peticiones lentas a /api/lento (3 s)")
    for i in range(1, veces + 1):
        st, body = http("GET", f"{API}/api/lento?segundos=3", token=token)
        show(f"GET /api/lento #{i:02d}", st, body, 200)


# ---------------------------------------------------------------- seguimiento de alertas
def estado_alertas():
    auth = f"{ENV.get('GRAFANA_ADMIN_USER', 'admin')}:{ENV.get('GRAFANA_ADMIN_PASSWORD', 'admin')}"
    st, body = http("GET", f"{GRAFANA}/api/prometheus/grafana/api/v1/rules", auth=auth)
    if st != 200:
        return None
    out = {}
    for group in body.get("data", {}).get("groups", []):
        for rule in group.get("rules", []):
            out[rule["name"]] = rule.get("state", "?")
    return out


def esperar_alertas(max_min=5):
    title("Seguimiento de alertas en Grafana (FIRING -> RESOLVED)")
    print("  Las reglas se evalúan cada 10 s; los contadores salen de la ventana de 1 min en ~60-80 s.")
    vistos_firing, previo = set(), None
    limite = time.time() + max_min * 60
    while time.time() < limite:
        estados = estado_alertas()
        if estados is None:
            print(f"  {C['y']}No se pudo consultar Grafana (revisa GRAFANA_ADMIN_* en .env){C['x']}")
            return
        if estados != previo:
            linea = " | ".join(
                f"{(C['r'] if s == 'firing' else C['y'] if s == 'pending' else C['g'])}{n.split(' - ')[-1]}: {s.upper()}{C['x']}"
                for n, s in estados.items())
            print(f"  [{ts()}] {linea}")
            previo = estados
        vistos_firing |= {n for n, s in estados.items() if s == "firing"}
        if vistos_firing and all(estados.get(n) != "firing" for n in vistos_firing):
            print(f"\n  {C['g']}{C['b']}[{ts()}] Todas las alertas disparadas volvieron a estado normal -> "
                  f"Telegram recibe el mensaje RESOLVED.{C['x']}")
            return
        time.sleep(5)
    print(f"  {C['y']}Tiempo de espera agotado.{C['x']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("escenario", nargs="?", default="todo", choices=["normal", "seguridad", "operativo", "latencia", "todo"])
    parser.add_argument("--no-esperar", action="store_true", help="no esperar el RESOLVED de Grafana")
    args = parser.parse_args()

    token = escenario_normal()
    if args.escenario in ("seguridad", "todo"):
        escenario_seguridad(token)
    if args.escenario in ("operativo", "todo"):
        escenario_operativo(token)
    if args.escenario == "latencia":
        escenario_latencia(token)
    if args.escenario != "normal" and not args.no_esperar:
        esperar_alertas()


if __name__ == "__main__":
    main()
