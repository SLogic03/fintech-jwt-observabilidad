#!/bin/bash
# Despliegue completo en AWS desde CloudShell (no necesita access keys ni instalar nada).
# Subir a CloudShell este archivo y el .env, y ejecutar:
#   bash aws.sh          crea el Security Group y la EC2, instala Docker y levanta el sistema
#   bash aws.sh ip       autoriza otra IP para entrar a Grafana (por ejemplo, la red de la universidad)
#   bash aws.sh estado   muestra la IP publica, las reglas de red y los contenedores
#   bash aws.sh borrar   elimina la instancia, el Security Group y la llave
set -euo pipefail

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
NOMBRE="fintech-jwt-observabilidad"
REPO="https://github.com/SLogic03/fintech-jwt-observabilidad.git"
SG_NOMBRE="fintech-sg"
KEY="fintech-key"
PEM="$HOME/$KEY.pem"
ENV_FILE="$(cd "$(dirname "$0")" && pwd)/.env"
export AWS_PAGER=""

ec2() { aws ec2 --region "$REGION" "$@"; }
paso() { echo; echo "=== $* ==="; }
fallo() { echo "ERROR: $*" >&2; exit 1; }

sg_id() {
  ec2 describe-security-groups --filters "Name=group-name,Values=$SG_NOMBRE" \
    --query 'SecurityGroups[0].GroupId' --output text
}
instancia() {
  ec2 describe-instances --filters "Name=tag:Name,Values=$NOMBRE" \
    "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query 'Reservations[0].Instances[0].InstanceId' --output text
}
ip_publica() {
  ec2 describe-instances --instance-ids "$1" \
    --query 'Reservations[0].Instances[0].PublicIpAddress' --output text
}
abrir() {  # abrir <puerto> <cidr> <descripcion>; si la regla ya existe no pasa nada
  local salida
  if salida=$(ec2 authorize-security-group-ingress --group-id "$SG" --ip-permissions \
      "IpProtocol=tcp,FromPort=$1,ToPort=$1,IpRanges=[{CidrIp=$2,Description=$3}]" 2>&1); then
    echo "  puerto $1 <- $2 ($3)"
  elif [[ "$salida" == *InvalidPermission.Duplicate* ]]; then
    echo "  puerto $1 <- $2 (ya estaba)"
  else
    fallo "$salida"
  fi
}
pedir_ip() {
  local ip
  echo "Abre https://checkip.amazonaws.com en el navegador donde vas a usar Grafana."
  read -rp "Pega aqui esa IP: " ip
  [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || fallo "'$ip' no es una IP valida (ejemplo: 190.15.20.30)"
  abrir 3000 "$ip/32" Grafana-SRE
}
remoto() {
  ssh -i "$PEM" -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
    -o ConnectTimeout=5 -o ServerAliveInterval=20 "ubuntu@$IP" "$@"
}
abrir_ssh() { abrir 22 "$(curl -fsS https://checkip.amazonaws.com)/32" SSH-CloudShell; }

crear() {
  [ -f "$ENV_FILE" ] || fallo "falta el archivo .env junto a aws.sh (subelo con Actions > Upload file)"

  paso "1/6 Security Group"
  SG=$(sg_id)
  if [ "$SG" = "None" ]; then
    VPC=$(ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)
    [ "$VPC" != "None" ] || fallo "la region $REGION no tiene VPC por defecto"
    SG=$(ec2 create-security-group --vpc-id "$VPC" --group-name "$SG_NOMBRE" \
      --description "Fintech JWT y observabilidad" --query GroupId --output text)
  fi
  pedir_ip
  abrir_ssh
  abrir 5001 0.0.0.0/0 Identidad
  abrir 5002 0.0.0.0/0 API-Transacciones
  echo "  puerto 9090 (Prometheus): cerrado"

  paso "2/6 Instancia EC2"
  ID=$(instancia)
  if [ "$ID" = "None" ]; then
    ec2 delete-key-pair --key-name "$KEY" >/dev/null
    rm -f "$PEM"
    (umask 077; ec2 create-key-pair --key-name "$KEY" --query KeyMaterial --output text > "$PEM")
    AMI=$(aws ssm get-parameter --region "$REGION" --query Parameter.Value --output text \
      --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id)
    ID=$(ec2 run-instances --image-id "$AMI" --instance-type t3.small --key-name "$KEY" \
      --security-group-ids "$SG" \
      --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=20,VolumeType=gp3}' \
      --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$NOMBRE}]" \
      --query 'Instances[0].InstanceId' --output text)
  else
    [ -f "$PEM" ] || fallo "ya existe la instancia $ID pero falta $PEM; ejecuta 'bash aws.sh borrar' y repite"
    ec2 start-instances --instance-ids "$ID" >/dev/null
  fi
  ec2 wait instance-running --instance-ids "$ID"
  IP=$(ip_publica "$ID")
  echo "  $ID con IP $IP"

  paso "3/6 Esperando a que Ubuntu termine de arrancar"
  for i in $(seq 1 40); do
    remoto true 2>/dev/null && break
    [ "$i" -lt 40 ] || fallo "la instancia no responde por SSH"
    sleep 5
  done
  remoto 'cloud-init status --wait >/dev/null 2>&1 || true'

  paso "4/6 Instalando Docker y clonando el repositorio"
  remoto "command -v docker >/dev/null || (curl -fsSL https://get.docker.com | sudo sh) >/tmp/docker.log 2>&1
    docker --version || { tail -20 /tmp/docker.log; exit 1; }
    [ -d fintech ] && git -C fintech pull -q || git clone -q $REPO fintech"

  paso "5/6 Copiando el .env y levantando los contenedores"
  tr -d '\r' < "$ENV_FILE" | remoto 'umask 077; cat > fintech/.env'
  remoto 'cd fintech && sudo docker compose up -d --build --quiet-pull 2>&1 | tail -8'

  paso "6/6 Comprobando los servicios desde internet"
  for url in "http://$IP:5001/health" "http://$IP:5002/health"; do
    for i in $(seq 1 30); do
      curl -fsS -m 5 "$url" 2>/dev/null && break
      [ "$i" -lt 30 ] || fallo "$url no responde"
      sleep 3
    done
  done
  remoto 'for i in $(seq 1 30); do curl -fsS localhost:3000/api/health >/dev/null 2>&1 && exit 0; sleep 3; done; exit 1' \
    || fallo "Grafana no arranco; revisa: bash aws.sh estado"

  cat <<FIN

LISTO. El sistema esta corriendo en AWS ($REGION).
  Grafana:    http://$IP:3000
  Identidad:  http://$IP:5001/.well-known/jwks.json
  API:        http://$IP:5002/health

Para la demo, en PowerShell, dentro de la carpeta del repo en tu PC:
  \$env:IDENTITY_URL="http://$IP:5001"; \$env:API_URL="http://$IP:5002"; \$env:GRAFANA_URL="http://$IP:3000"
  python scripts/simular_incidentes.py todo
FIN
}

autorizar_ip() {
  SG=$(sg_id); [ "$SG" != "None" ] || fallo "todavia no existe el Security Group"
  pedir_ip
}

estado() {
  ID=$(instancia); [ "$ID" != "None" ] || fallo "no hay instancia creada en $REGION"
  IP=$(ip_publica "$ID"); SG=$(sg_id)
  echo "Instancia: $ID   IP: $IP   Region: $REGION"
  ec2 describe-security-groups --group-ids "$SG" --output table \
    --query "SecurityGroups[0].IpPermissions[].{Puerto:FromPort,Origen:join(', ',IpRanges[].CidrIp)}"
  abrir_ssh
  remoto 'cd fintech && sudo docker compose ps; sudo docker compose logs --tail 5 grafana'
}

borrar() {
  ID=$(instancia)
  if [ "$ID" != "None" ]; then
    ec2 terminate-instances --instance-ids "$ID" >/dev/null
    echo "Eliminando $ID..."
    ec2 wait instance-terminated --instance-ids "$ID"
  fi
  SG=$(sg_id)
  [ "$SG" = "None" ] || ec2 delete-security-group --group-id "$SG" >/dev/null
  ec2 delete-key-pair --key-name "$KEY" >/dev/null
  rm -f "$PEM"
  echo "Todo eliminado."
}

case "${1:-crear}" in
  crear) crear ;;
  ip) autorizar_ip ;;
  estado) estado ;;
  borrar) borrar ;;
  *) fallo "opcion desconocida: $1 (usa: ip, estado o borrar)" ;;
esac
