#!/usr/bin/env bash
# Backup completo do HyBrazil Cases no servidor de PRODUCAO: banco + anexos, numa pasta so.
# Mesmo formato do scripts\backup.ps1 (Windows), aceito pelo restaurar-backup.sh:
#   <destino>/<nome>-<data-hora>/
#       banco.dump   banco inteiro (pg_dump, formato custom)
#       anexos/      copia dos arquivos anexados (UPLOAD_DIR)
#       info.txt     data, versao do codigo e contagens, para conferir na restauracao
#
#   sudo bash scripts/producao/backup.sh [--nome NOME] [--destino PASTA] [--parar] [--sem-anexos]
#
# Opcoes:
#   --nome NOME     prefixo da pasta (padrao: backup)
#   --destino PASTA onde gravar (padrao: /var/backups/hybrazil-cases; acessivel so pelo root)
#   --parar         para o site antes do backup e o DEIXA PARADO no fim. Use na mudanca de servidor,
#                   para ninguem criar cases depois do backup.
#   --sem-anexos    so o banco
# Sem --parar o site continua no ar: o banco e as contagens saem do mesmo instante (snapshot).
set -euo pipefail

APP_USER=hybrazil
SERVICO=hybrazil-cases
PG_BIN=${PG_BIN:-/usr/pgsql-18/bin}
RAIZ=$(cd "$(dirname "$0")/../.." && pwd)
ENV_ARQ=$RAIZ/backend/.env

NOME=backup
DESTINO=/var/backups/hybrazil-cases
PARAR=0
SEM_ANEXOS=0
while [ $# -gt 0 ]; do
    case "$1" in
        --nome) NOME=$2; shift 2 ;;
        --destino) DESTINO=$2; shift 2 ;;
        --parar) PARAR=1; shift ;;
        --sem-anexos) SEM_ANEXOS=1; shift ;;
        *) echo "Opcao desconhecida: $1" >&2; exit 1 ;;
    esac
done
[[ "$NOME" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "Nome invalido: $NOME (use letras, numeros, - e _)." >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || { echo "Rode com sudo: sudo bash $0" >&2; exit 1; }
[ -f "$ENV_ARQ" ] || { echo "Nao achei $ENV_ARQ." >&2; exit 1; }

valor_env() { grep -m1 "^$1=" "$ENV_ARQ" | cut -d= -f2- | tr -d '\r'; }
URL=$(valor_env DATABASE_URL)
UPLOADS=$(valor_env UPLOAD_DIR)
[[ "$URL" =~ ^postgresql\+psycopg://([^:]+):([^@]+)@([^:/]+):([0-9]+)/([^?]+) ]] || { echo "DATABASE_URL em formato inesperado." >&2; exit 1; }
export PGUSER=${BASH_REMATCH[1]} PGPASSWORD=${BASH_REMATCH[2]} PGHOST=${BASH_REMATCH[3]} PGPORT=${BASH_REMATCH[4]}
BANCO=${BASH_REMATCH[5]}

PASTA=$DESTINO/$NOME-$(date +%Y%m%d-%H%M%S)
umask 077
install -d -m 700 "$DESTINO" "$PASTA"

if [ $PARAR -eq 1 ] && systemctl is-active --quiet "$SERVICO" 2>/dev/null; then
    echo "Parando o site ($SERVICO) para o backup..."
    systemctl stop "$SERVICO"
fi

# Uma transacao aberta "congela" o banco num instante (snapshot); o pg_dump e as contagens usam esse
# mesmo instante. Assim o info.txt bate com o banco.dump mesmo com gente usando o site.
coproc SESSAO { "$PG_BIN/psql" -X -q -t -A -v ON_ERROR_STOP=1 -d "$BANCO" 2>&1; }
echo "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot();" >&"${SESSAO[1]}"
read -r -t 30 -u "${SESSAO[0]}" SNAP || true
SNAP=${SNAP%$'\r'}
[[ "$SNAP" =~ ^[0-9A-F-]+$ ]] || { echo "Nao consegui abrir a conexao com o banco: $SNAP" >&2; exit 1; }

echo "Copiando o banco '$BANCO'..."
"$PG_BIN/pg_dump" -Fc --snapshot="$SNAP" -f "$PASTA/banco.dump" "$BANCO"
CONTAGENS=$("$PG_BIN/psql" -X -q -t -A -F= -v ON_ERROR_STOP=1 -d "$BANCO" <<EOF
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET TRANSACTION SNAPSHOT '$SNAP';
select 'projetos', count(*) from projetos union all select 'tickets', count(*) from tickets
union all select 'comentarios', count(*) from comentarios union all select 'anexos', count(*) from anexos
union all select 'atividades', count(*) from atividades union all select 'labels', count(*) from labels
union all select 'usuarios', count(*) from usuarios;
COMMIT;
EOF
)
CONTAGENS=$(printf '%s\n' "$CONTAGENS" | tr -d '\r')
echo "COMMIT;" >&"${SESSAO[1]}"
exec {SESSAO[1]}>&-
wait "$SESSAO_PID" 2>/dev/null || true

if [ $SEM_ANEXOS -eq 1 ]; then
    arquivos="nao copiados (--sem-anexos)"
else
    echo "Copiando os anexos de $UPLOADS..."
    install -d -m 700 "$PASTA/anexos"
    rsync -a "$UPLOADS/" "$PASTA/anexos/"
    arquivos="$(find "$PASTA/anexos" -type f | wc -l) arquivos, $(du -sm "$PASTA/anexos" | cut -f1) MB"
fi

commit=$(git -C "$RAIZ" log -1 --format='%h %s' 2>/dev/null || true)
cat >"$PASTA/info.txt" <<EOF
Backup do HyBrazil Cases
Data:    $(date '+%d/%m/%Y %H:%M:%S')
Banco:   $BANCO em $PGHOST:$PGPORT
Codigo:  $commit
Anexos:  $arquivos (origem: $UPLOADS)
Servidor: $(hostname)

Contagens no momento do backup:
$CONTAGENS
EOF

echo
echo "Backup pronto: $PASTA ($(du -sh "$PASTA" | cut -f1))"
echo "$CONTAGENS" | sed 's/^/  /'
if [ $PARAR -eq 1 ]; then
    echo
    echo "O site ficou PARADO (--parar). Para religar neste servidor: sudo systemctl start $SERVICO"
fi
