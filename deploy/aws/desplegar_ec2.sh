#!/bin/bash
# Despliegue en AWS con AWS CLI: Security Group acotado + instancia EC2 con Docker Compose.
# Requisitos: aws configure (o credenciales de AWS Academy), un key pair existente.
#   ./desplegar_ec2.sh <nombre-key-pair> [region]
set -euo pipefail
KEY_NAME="${1:?Uso: $0 <key-pair> [region]}"
REGION="${2:-us-east-1}"
MY_IP="$(curl -s https://checkip.amazonaws.com)/32"
VPC_ID=$(aws ec2 describe-vpcs --region "$REGION" --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
AMI_ID=$(aws ssm get-parameter --region "$REGION" \
  --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id --query Parameter.Value --output text)

SG_ID=$(aws ec2 create-security-group --region "$REGION" --vpc-id "$VPC_ID" \
  --group-name fintech-sg --description "Fintech JWT + Observabilidad" --query GroupId --output text)

# Reglas de entrada (principio de mínimo privilegio):
#   22   SSH                -> solo mi IP
#   3000 Grafana            -> solo mi IP (equipo SRE)
#   5001 Servicio Identidad -> público (clientes hacen login)
#   5002 API Transacciones  -> público (clientes consumen con JWT)
#   9090 Prometheus         -> NO se abre (solo red interna de Docker / 127.0.0.1)
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_ID" --ip-permissions \
  "IpProtocol=tcp,FromPort=22,ToPort=22,IpRanges=[{CidrIp=$MY_IP,Description=SSH-admin}]" \
  "IpProtocol=tcp,FromPort=3000,ToPort=3000,IpRanges=[{CidrIp=$MY_IP,Description=Grafana-SRE}]" \
  "IpProtocol=tcp,FromPort=5001,ToPort=5001,IpRanges=[{CidrIp=0.0.0.0/0,Description=Identity}]" \
  "IpProtocol=tcp,FromPort=5002,ToPort=5002,IpRanges=[{CidrIp=0.0.0.0/0,Description=Transactions-API}]"

INSTANCE_ID=$(aws ec2 run-instances --region "$REGION" --image-id "$AMI_ID" --instance-type t3.small \
  --key-name "$KEY_NAME" --security-group-ids "$SG_ID" --user-data file://user-data.sh \
  --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=20,VolumeType=gp3}' \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=fintech-jwt-observabilidad}]' \
  --query 'Instances[0].InstanceId' --output text)
aws ec2 wait instance-running --region "$REGION" --instance-ids "$INSTANCE_ID"
PUBLIC_IP=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$INSTANCE_ID" \
  --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "Instancia: $INSTANCE_ID  IP: $PUBLIC_IP  SG: $SG_ID"
echo "ssh -i $KEY_NAME.pem ubuntu@$PUBLIC_IP   -> editar /opt/fintech/.env y 'docker compose up -d --build'"
echo "Grafana: http://$PUBLIC_IP:3000   Identidad: http://$PUBLIC_IP:5001   API: http://$PUBLIC_IP:5002"
