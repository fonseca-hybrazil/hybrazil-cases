#!/usr/bin/env bash
# Liga (ou desliga) a API de exportacao do HyBrazil Cases, usada para migrar os cases para outro sistema.
# Guia: docs/producao/06-exportacao.md
#
#   cd /opt/hybrazil-cases
#   sudo bash scripts/producao/gerar-token-exportacao.sh [--valido-ate AAAA-MM-DD] [--ips LISTA | --sem-ips]
#   sudo bash scripts/producao/gerar-token-exportacao.sh --revogar
#
# Gera um token novo (o anterior deixa de valer), mostra o token UMA vez na tela, grava so o SHA-256 dele
# no backend/.env e reinicia o servico. O token em si nao fica gravado no servidor.
#
# Opcoes:
#   --valido-ate DATA  ultimo dia em que o token vale (padrao: hoje + 60 dias). Sugestao: data do corte + 2 semanas
#   --ips LISTA        IPs ou faixas de onde o destino acessa, separados por virgula (ex.: 203.0.113.7,198.51.100.0/24)
#   --sem-ips          tira a restricao de IP
#                      sem --ips nem --sem-ips, a restricao que ja existir no .env e mantida
#   --revogar          apaga as linhas EXPORT_* do .env e reinicia: a API volta a responder 404
set -euo pipefail

SERVICO=hybrazil-cases
RAIZ=$(cd "$(dirname "$0")/../.." && pwd)
ENV_ARQ=$RAIZ/backend/.env
UNIT=/etc/systemd/system/$SERVICO.service
URL_API=/api/export/v1/resumo

VALIDO=$(date -d '+60 days' +%F)
IPS=
MEXER_IPS=0
REVOGAR=0
while [ $# -gt 0 ]; do
    case "$1" in
        --valido-ate) VALIDO=${2:-}; shift 2 ;;
        --ips) IPS=${2:-}; MEXER_IPS=1; shift 2 ;;
        --sem-ips) IPS=; MEXER_IPS=1; shift ;;
        --revogar) REVOGAR=1; shift ;;
        *) echo "Opcao desconhecida: $1" >&2; exit 1 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "Rode com sudo: sudo bash $0" >&2; exit 1; }
[ -f "$ENV_ARQ" ] || { echo "Nao achei $ENV_ARQ. O sistema ja foi instalado (scripts/producao/instalar.sh)?" >&2; exit 1; }
PORTA=8093
if [ -f "$UNIT" ]; then
    PORTA=$(grep -o -- '--port [0-9]*' "$UNIT" | awk '{print $2}')
    PORTA=${PORTA:-8093}
fi

if [ "$REVOGAR" -eq 0 ]; then
    [[ "$VALIDO" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && [ "$(date -d "$VALIDO" +%F 2>/dev/null)" = "$VALIDO" ] \
        || { echo "Data invalida: '$VALIDO' (use AAAA-MM-DD)." >&2; exit 1; }
    if [[ "$VALIDO" < "$(date +%F)" ]]; then echo "A data $VALIDO ja passou." >&2; exit 1; fi
    if [ -n "$IPS" ]; then
        IPS=$(echo "$IPS" | tr -d ' ')
        [[ "$IPS" =~ ^[0-9a-fA-F.:/,]+$ ]] || { echo "Lista de IPs invalida: $IPS" >&2; exit 1; }
    fi
fi

# Reescreve o .env sem as linhas da exportacao (e sem EXPORT_IPS, se for para mudar) e acrescenta as novas.
# "cat > arquivo" mantem o dono e as permissoes do .env original.
tirar='^(# API de exportacao|EXPORT_TOKEN_SHA256=|EXPORT_VALIDO_ATE=)'
if [ "$REVOGAR" -eq 1 ] || [ "$MEXER_IPS" -eq 1 ]; then
    tirar='^(# API de exportacao|EXPORT_TOKEN_SHA256=|EXPORT_VALIDO_ATE=|EXPORT_IPS=)'
fi
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
grep -v -E "$tirar" "$ENV_ARQ" > "$TMP" || true

TOKEN=
if [ "$REVOGAR" -eq 0 ]; then
    TOKEN=$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')   # 256 bits, 43 caracteres
    HASH=$(printf '%s' "$TOKEN" | sha256sum | cut -d' ' -f1)
    {
        echo "# API de exportacao (gerar-token-exportacao.sh, $(date '+%Y-%m-%d %H:%M')): so o hash do token fica aqui"
        echo "EXPORT_TOKEN_SHA256=$HASH"
        echo "EXPORT_VALIDO_ATE=$VALIDO"
        if [ "$MEXER_IPS" -eq 1 ] && [ -n "$IPS" ]; then echo "EXPORT_IPS=$IPS"; fi
    } >> "$TMP"
fi
cat "$TMP" > "$ENV_ARQ"

echo "== Reiniciando o servico"
systemctl restart "$SERVICO"
no_ar=0
for _ in $(seq 1 60); do
    sleep 0.5
    if curl -fsS -m 3 "http://127.0.0.1:$PORTA/api/saude" >/dev/null 2>&1; then no_ar=1; break; fi
done
[ "$no_ar" -eq 1 ] || { echo "O site nao respondeu depois de reiniciar. Veja: journalctl -u $SERVICO -n 50" >&2; exit 1; }

# Confere a API pela porta local. O token vai pela entrada padrao do curl, para nao aparecer na lista de processos.
status=$(printf 'Authorization: Bearer %s\n' "$TOKEN" \
    | curl -s -o /dev/null -w '%{http_code}' -m 10 -H @- "http://127.0.0.1:$PORTA$URL_API" || true)

if [ "$REVOGAR" -eq 1 ]; then
    if [ "$status" = "404" ]; then
        echo "OK: API de exportacao desligada (responde 404). O token antigo nao vale mais."
    else
        echo "Atencao: a API respondeu $status em vez de 404. Confira o $ENV_ARQ." >&2; exit 1
    fi
    exit 0
fi

case "$status" in
    200) echo "OK: API de exportacao ligada." ;;
    403) echo "OK: API ligada. Daqui ela responde 403 porque este servidor nao esta na lista de IPs, como esperado." ;;
    *) echo "Atencao: a API respondeu $status. Veja: journalctl -u $SERVICO -n 50" >&2; exit 1 ;;
esac
echo
echo "Endereco: https://<seu-dominio>/api/export/v1   (o mesmo dominio do site)"
echo "Valido ate: $VALIDO (inclusive)"
if grep -q '^EXPORT_IPS=' "$ENV_ARQ"; then
    echo "IPs permitidos: $(grep '^EXPORT_IPS=' "$ENV_ARQ" | cut -d= -f2-)"
else
    echo "IPs permitidos: qualquer um"
fi
echo
echo "Token (aparece so agora; guarde num cofre de senhas e entregue a equipe do destino por canal seguro):"
echo
echo "    $TOKEN"
echo
echo "Ele da leitura de todos os cases. Para desligar: sudo bash $0 --revogar"
