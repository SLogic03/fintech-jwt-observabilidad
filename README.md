# Sistema Distribuido con Identidad JWT y Alertas Automáticas de Incidentes

**Grafana + Prometheus + Bot de Telegram** · Aplicaciones Distribuidas, ESPE

Una fintech tiene dos microservicios:

- un **Servicio de Identidad**, que autentica usuarios y emite tokens **JWT firmados con RS256**;
- una **API de Transacciones**, protegida con esos tokens.

Ambos exponen métricas en formato Prometheus. Grafana las muestra en un tablero y, cuando ocurre un incidente operativo o de seguridad, envía alertas automáticas a un grupo de Telegram con los estados **FIRING** y **RESOLVED**.

![Arquitectura](docs/arquitectura.svg)

## Componentes

| Servicio | Puerto | Descripción |
|---|---|---|
| `identity-service` | 5001 | Flask + PyJWT. Endpoints: `POST /auth/login`, `GET /auth/verify`, `GET /.well-known/jwks.json`, `/metrics` |
| `transactions-api` | 5002 | Flask. Endpoints: `GET/POST /api/pagos`, `GET /api/admin/reportes` (solo admin), `GET /api/error` (500 simulado), `GET /api/lento`, `/metrics`. Valida el JWT con la llave pública que obtiene del JWKS |
| `prometheus` | 9090 (solo `127.0.0.1`) | Lee `/metrics` de ambos servicios cada 5 s |
| `grafana` | 3000 | Data source, tablero, reglas de alerta, contact point de Telegram, notification policy y plantilla del mensaje. Todo se crea por **provisioning** al iniciar (infraestructura como código) |

### Seguridad del servicio de identidad

- **Firma asimétrica RS256.** El par de llaves RSA de 2048 bits se genera al primer arranque dentro del volumen `jwt-keys`. La llave privada nunca sale del servicio de identidad. La API solo conoce la llave pública, que obtiene del endpoint **JWKS**; es el mismo modelo que usa Amazon Cognito.
- **Claims del token:** `sub`, `name`, `role` (`admin` o `cliente`), `iss`, `aud`, `iat`, `nbf`, `exp` y `jti`. La expiración se configura con `JWT_EXP_SECONDS`.
- **Validaciones de la API:** firma, algoritmo permitido (solo RS256, así que se rechaza `alg=none`), `exp`, `iss`, `aud` y los claims obligatorios.
- **Códigos de respuesta:**
  - `401 Unauthorized`: falta el token, o el token está expirado, alterado o es inválido. La respuesta incluye el encabezado `WWW-Authenticate`.
  - `403 Forbidden`: el token es válido pero el rol no tiene permiso. Por ejemplo, un `cliente` que llama a `/api/admin/reportes`.
- **Contraseñas:** se guardan solo como hash (werkzeug, scrypt/pbkdf2) y se leen del archivo `.env`.
- **Contenedores:** corren con un usuario no-root y tienen healthchecks.

### Métricas expuestas

| Métrica | Tipo | Labels |
|---|---|---|
| `http_requests_total` | counter | `service`, `method`, `endpoint`, `status` (200, 401, 403, 500…) |
| `http_request_duration_seconds` | histogram | `service`, `endpoint` (para calcular la latencia p50, p95 y p99) |
| `auth_login_attempts_total` | counter | `result` (`success` o `invalid_credentials`) |
| `auth_token_rejections_total` | counter | `reason` (`missing`, `expired`, `invalid_signature`, `invalid`, `forbidden_role`) |

## Reglas de alerta (Grafana Alerting → Telegram)

| # | Incidente | Consulta PromQL | Umbral | Severidad |
|---|---|---|---|---|
| 1 | **Operativo (disponibilidad)** | `sum by (service)(round(increase(http_requests_total{service="transactions-api",status="500"}[1m])))` | **> 5 en 1 min** | critical |
| 2 | **Seguridad (identidad)** | `sum by (service)(round(increase(http_requests_total{status=~"401\|403"}[1m])))` | **> 10 en 1 min** | critical |
| 3 | Extra: degradación | `histogram_quantile(0.95, …http_request_duration_seconds_bucket…[1m])` | **p95 > 2 s** | warning |

Configuración de la evaluación y el envío:

- Las reglas se evalúan cada **10 s**.
- La notification policy agrupa por `alertname` y `service`, con `group_wait` de 5 s y `group_interval` de 15 s, y enruta todo al contact point `telegram-sre`.
- El mensaje usa la plantilla `fintech.telegram` en HTML. Incluye el **estado (FIRING/RESOLVED), el nombre del incidente, el tipo, la severidad, el servicio afectado, el valor alcanzado, el umbral, la hora de inicio y fin, y la acción sugerida**.

Archivos de configuración: [`grafana/provisioning/alerting/`](grafana/provisioning/alerting).

## Puesta en marcha

Requisitos: Docker y Docker Compose v2, y Python 3.10 o superior (solo para el script de simulación, que no necesita dependencias externas).

```bash
git clone <URL-del-repo> && cd fintech-jwt-observabilidad
cp .env.example .env        # completar TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID y las contraseñas
docker compose up -d --build
docker compose ps           # los 4 contenedores deben estar "Up" y las APIs en "healthy"
```

| URL | Uso |
|---|---|
| http://localhost:3000 | Grafana. Usuario y clave definidos en `.env`. Abre directamente el tablero *Fintech* |
| http://localhost:5001/.well-known/jwks.json | Llave pública del servicio de identidad |
| http://localhost:9090 | Prometheus (solo desde el host) |

### Configurar el bot de Telegram

1. En Telegram, abrir **@BotFather**, enviar `/newbot` y copiar el **Bot API Token**.
2. Crear un grupo (por ejemplo, *Fintech SRE*), agregar el bot y escribir un mensaje en el grupo.
3. Abrir `https://api.telegram.org/bot<TOKEN>/getUpdates` y copiar el valor de `chat.id` (en grupos es un número negativo).
4. Guardar ambos valores en `.env` y ejecutar `docker compose up -d grafana`.
5. En Grafana, ir a **Alerting → Contact points → telegram-sre → Test**. El mensaje de prueba debe llegar al grupo.

> Grafana interpreta como número el Chat ID interpolado y falla al aprovisionarlo. Por eso el `entrypoint` del contenedor copia el provisioning y escribe el Chat ID como texto antes de iniciar Grafana (ver `docker-compose.yml`).

## Simulación de incidentes (Fase 4)

```bash
python scripts/simular_incidentes.py todo        # los 3 escenarios y espera el RESOLVED
python scripts/simular_incidentes.py seguridad   # solo el ataque 401/403
python scripts/simular_incidentes.py operativo   # solo los errores 500
python scripts/simular_incidentes.py latencia    # extra: p95 > 2 s
```

1. **Flujo normal:**
   - login de `cliente`, obtención del JWT (se decodifican el header y el payload);
   - `/auth/verify` devuelve 200, `POST /api/pagos` devuelve 201 y `GET /api/pagos` devuelve 200;
   - el `admin` consulta `/api/admin/reportes` y recibe 200.
2. **Incidente de seguridad:**
   - **15 logins seguidos con contraseña incorrecta** (401);
   - una petición sin token, un **JWT alterado** (`role=admin` con la firma original), un JWT con `alg=none` y un **JWT expirado** (todos 401);
   - un `cliente` que intenta entrar a un endpoint de admin (403).
   - Resultado: **dispara la Alerta 2**.
3. **Incidente operativo:** 10 llamadas a `/api/error` (HTTP 500), que **disparan la Alerta 1**.

Al final, el script consulta la API de Grafana y muestra el paso de **FIRING a RESOLVED**, que ocurre unos 60 a 80 s después, cuando los contadores salen de la ventana de 1 minuto. En ese momento Telegram recibe el mensaje de recuperación.

## Evidencias

Simulación ejecutada en local el 14/12/2026. El registro completo está en [`docs/evidencias/simulacion.log`](docs/evidencias/simulacion.log).

| Alertas FIRING en Telegram | Recuperación RESOLVED |
|---|---|
| ![FIRING](docs/capturas/telegram_firing.png) | ![RESOLVED](docs/capturas/telegram_resolved.png) |

![Tablero de Grafana durante la simulación](docs/capturas/03_dashboard_incidente.png)

## Seguridad de red (equivalente a los Security Groups)

| Puerto | Servicio | Origen permitido |
|---|---|---|
| 22 | SSH | solo mi IP `/32` |
| 3000 | Grafana | solo mi IP `/32` (equipo SRE) |
| 5001 | Servicio de Identidad | `0.0.0.0/0` |
| 5002 | API de Transacciones | `0.0.0.0/0` |
| 9090 | Prometheus | **no se abre** (red interna de Docker y `127.0.0.1`) |

En Docker, la red `backend` aísla las APIs y la red `monitoring` aísla Grafana. Grafana no tiene acceso directo a las APIs; solo consulta a Prometheus.

### Despliegue en AWS EC2

El sistema se desplegó en una instancia `t3.small` con Ubuntu 24.04 (región `us-east-2`). El script [`deploy/aws/aws.sh`](deploy/aws/aws.sh) se ejecuta desde **AWS CloudShell**, así que no hace falta instalar nada ni crear access keys:

1. Abrir CloudShell en la consola de AWS.
2. Subir `aws.sh` y el `.env` con **Actions → Upload file**.
3. Ejecutar:

```bash
bash aws.sh          # Security Group + EC2 + Docker + contenedores, y comprueba que respondan
bash aws.sh ip       # autoriza otra IP para entrar a Grafana
bash aws.sh estado   # IP pública, reglas de red y contenedores
bash aws.sh borrar   # elimina todo para no generar costos
```

Para correr la simulación contra la EC2 se definen las variables `IDENTITY_URL`, `API_URL` y `GRAFANA_URL`; el script imprime los valores al terminar. Registro de la simulación en AWS: [`docs/evidencias/simulacion_aws.log`](docs/evidencias/simulacion_aws.log).

![Tablero de Grafana en EC2](docs/capturas/09_aws_dashboard.png)

## Estructura

```
├── identity-service/        # Servicio de identidad JWT RS256 (app.py, Dockerfile)
├── transactions-api/        # API de transacciones protegida (app.py, Dockerfile)
├── prometheus/prometheus.yml
├── grafana/
│   ├── provisioning/        # datasource, dashboards, alerting (reglas, contact point, policy, plantilla)
│   └── dashboards/fintech.json
├── scripts/simular_incidentes.py
├── deploy/aws/              # aws.sh (despliegue en EC2 desde CloudShell)
├── docs/                    # arquitectura.svg, capturas, informe
├── docker-compose.yml
└── .env.example             # sin secretos; el .env real está en .gitignore
```

## Manejo de secretos

- El token de Telegram, el Chat ID, las contraseñas y la configuración JWT se leen solo del archivo `.env`, que está en `.gitignore`.
- Las llaves RSA (`*.pem`) se generan en un volumen de Docker y tampoco se suben al repositorio.
- `docker compose` se detiene con un error si falta alguna variable obligatoria (`${VAR:?}`).
