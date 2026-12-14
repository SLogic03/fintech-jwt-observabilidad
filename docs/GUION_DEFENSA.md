# Guion de defensa (aprox. 8–10 min)

## 0. Antes de entrar (2 min)
```powershell
docker compose up -d
docker compose ps
```
Debes tener abiertos:
- Grafana: http://localhost:3000, en el tablero *Fintech*;
- Telegram, en el grupo SRE;
- una terminal en la carpeta del repo.

## 1. Arquitectura (1 min) — `docs/arquitectura.svg`
- Hay dos microservicios. **Identidad** firma JWT con **RS256** (llave privada) y publica la llave pública en **JWKS**. La **API** valida los tokens con esa llave pública, igual que con Cognito.
- Cada servicio expone `/metrics`. Prometheus los lee cada 5 s, Grafana evalúa las reglas cada 10 s y envía las alertas a Telegram.
- Redes de Docker: `backend` y `monitoring`. Solo se publican 5001, 5002 y 3000. Prometheus queda en 127.0.0.1. Es el equivalente al Security Group (tabla del README).

## 2. Demo en vivo (4 min)
```powershell
python scripts/simular_incidentes.py todo
```
Qué mostrar mientras corre el script:
1. **Flujo normal.** El script imprime el header (`alg RS256`, `kid`) y el payload (`role`, `exp`, `iss`, `aud`). Se ven las respuestas 200/201.
2. **Ataque.** 15 logins con contraseña incorrecta devuelven 401. Luego:
   - el JWT alterado (`role=admin`) devuelve 401 por *firma inválida*;
   - el JWT con `alg=none` devuelve 401;
   - el JWT expirado devuelve 401;
   - el cliente que entra al endpoint de admin recibe **403**.
3. **Fallo 500.** Se hacen 10 llamadas a `/api/error`.
4. En Grafana, los paneles 2 y 3 pasan la línea roja y las alertas cambian a **Firing**. En Telegram llegan las alertas 🚨 **FIRING**, con incidente, severidad, servicio y valor.
5. Unos 60 a 80 s después llega ✅ **RESOLVED**. El script lo confirma en la terminal.

## 3. Configuración en Grafana (1 min)
- **Alerting → Alert rules → Fintech:** las 3 reglas (500 > 5/min, 401/403 > 10/min, p95 > 2 s).
- **Contact points → telegram-sre → Test.**
- **Notification policies:** el enrutamiento a telegram-sre.
- Todo está aprovisionado como código en `grafana/provisioning/alerting/`.

## 4. Preguntas probables
- **¿Por qué RS256 y no HS256?**
  - Con HS256, la API necesitaría el mismo secreto que el emisor, y cualquiera que lo tenga puede fabricar tokens.
  - Con RS256, solo Identidad tiene la llave privada; los demás servicios solo verifican con la pública (JWKS). Además, permite rotar llaves usando el `kid`.
- **¿Qué pasa si alguien cambia el rol en el token?** La firma ya no coincide con el contenido y la API devuelve 401 `invalid_signature`.
- **¿Diferencia entre 401 y 403?**
  - 401: no estás autenticado; el token falta o es inválido o expiró.
  - 403: estás autenticado, pero tu rol no tiene permiso.
- **¿Cómo se evita el ataque `alg=none`?** Con la lista blanca `algorithms=["RS256"]` en `jwt.decode`.
- **¿Por qué `increase(...[1m])`?** Porque el umbral es "N errores en 1 minuto". `increase` calcula cuánto creció el contador en esa ventana. Las series se inicializan en 0 para que se cuente el primer error.
- **¿Cómo llega RESOLVED?** Cuando el contador sale de la ventana de 1 min, la condición deja de cumplirse. La regla vuelve a Normal y Grafana envía la notificación de resolución (`disableResolveMessage: false`).
- **¿Dónde están los secretos?** En `.env`, que está en `.gitignore`. Solo se sube `.env.example`. Las llaves RSA se generan en un volumen de Docker.
- **¿Y AWS?** El stack es el mismo y `deploy/aws/desplegar_ec2.sh` crea el Security Group y la EC2 con user-data. (Si no se desplegó en AWS, dilo con honestidad: se validó en Docker local con la misma topología.)
