#!/bin/bash
# User-data para Amazon EC2 (Ubuntu 24.04): instala Docker y levanta el stack.
# Reemplazar REPO_URL por la URL del repositorio en GitHub.
set -euxo pipefail
REPO_URL="https://github.com/USUARIO/fintech-jwt-observabilidad.git"
apt-get update -y
apt-get install -y ca-certificates curl git
curl -fsSL https://get.docker.com | sh
usermod -aG docker ubuntu
git clone "$REPO_URL" /opt/fintech
cd /opt/fintech
cp .env.example .env   # luego editar .env por SSH con el token del bot y las claves reales
echo "Editar /opt/fintech/.env y ejecutar: docker compose up -d --build" > /etc/motd
