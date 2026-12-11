"""API de exportação, somente leitura, para migrar o HyBrazil Cases para a Knowledge Base de outro sistema.

Fica desligada (todas as rotas respondem 404) enquanto EXPORT_TOKEN_SHA256 estiver vazio no backend/.env.
Não altera nada no banco: só lê. A versão de cada case é calculada na hora da consulta, sem tabela nova.
Especificação: documento "Migração do HyBrazil Cases para a Knowledge Base", parte B.
Como ligar, acompanhar e revogar: docs/producao/06-exportacao.md.
"""
import hashlib
import hmac
import ipaddress
import logging
import re
import sys
import threading
import time
from collections import deque
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import arquivos
from ..config import get_settings
from ..db import get_db, new_session
from ..models import Anexo, Icone, Usuario
from .usuarios import AVATAR_TIPOS

PREFIXO = "/api/export/v1"
log = logging.getLogger("hyora.exportacao")

MAX_IDS = 100
MAX_FALHAS, JANELA_S, BLOQUEIO_S = 20, 600, 600   # 20 tokens errados em 10 min bloqueiam o IP por 10 min


# =============================================================== acesso
_trava = threading.Lock()
_falhas: dict[str, deque] = {}
_bloqueado_ate: dict[str, float] = {}


def ligada() -> bool:
    return bool(get_settings().export_token_sha256.strip())


def ip_permitido(ip: str, lista: str) -> bool:
    """`lista`: IPs ou faixas (CIDR) separados por vírgula. Vazia = qualquer IP. Item inválido não libera nada."""
    itens = [i.strip() for i in lista.split(",") if i.strip()]
    if not itens:
        return True
    try:
        endereco = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for item in itens:
        try:
            if endereco in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            continue
    return False


def token_vencido(valido_ate: str, hoje: date | None = None) -> bool:
    """O token vale até o fim do dia `valido_ate` (AAAA-MM-DD). Data inválida conta como vencida."""
    if not valido_ate.strip():
        return False
    try:
        limite = date.fromisoformat(valido_ate.strip())
    except ValueError:
        return True
    return (hoje or date.today()) > limite


def _registrar_falha(ip: str, instante: float) -> None:
    with _trava:
        fila = _falhas.setdefault(ip, deque())
        fila.append(instante)
        while fila and fila[0] < instante - JANELA_S:
            fila.popleft()
        if len(fila) >= MAX_FALHAS:
            _bloqueado_ate[ip] = instante + BLOQUEIO_S
            fila.clear()
        if len(_falhas) > 10_000:  # não deixa a memória crescer com IPs antigos
            for chave in [k for k, f in _falhas.items() if not f or f[-1] < instante - JANELA_S]:
                del _falhas[chave]


def reiniciar_estado() -> None:
    """Zera tentativas, bloqueios e o cache de checksums (usado nos testes)."""
    with _trava:
        _falhas.clear()
        _bloqueado_ate.clear()
    with _trava_somas:
        _somas.clear()


def exigir_token(request: Request) -> None:
    s = get_settings()
    esperado = s.export_token_sha256.strip().lower()
    if not esperado:
        raise HTTPException(404, "Rota não encontrada.")
    ip = request.client.host if request.client else ""
    if not ip_permitido(ip, s.export_ips):
        raise HTTPException(403, "Acesso não permitido deste endereço.")
    instante = time.monotonic()
    with _trava:
        ate = _bloqueado_ate.get(ip, 0.0)
    if ate > instante:
        raise HTTPException(429, "Muitas tentativas com token inválido. Tente mais tarde.",
                            headers={"Retry-After": str(int(ate - instante) + 1)})
    tipo, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    recebido = hashlib.sha256(token.encode()).hexdigest() if tipo.lower() == "bearer" and token else ""
    if not recebido or not hmac.compare_digest(recebido.encode(), esperado.encode()):
        _registrar_falha(ip, instante)
        raise HTTPException(401, "Token ausente ou inválido.", headers={"WWW-Authenticate": "Bearer"})
    if token_vencido(s.export_valido_ate):
        raise HTTPException(401, "Token vencido.", headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})


def leitura(db: Session = Depends(get_db)) -> Session:
    """Cada resposta sai de uma única transação (foto do banco num instante), só de leitura, com datas em UTC."""
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    return db


router = APIRouter(prefix=PREFIXO, tags=["exportação"], dependencies=[Depends(exigir_token)],
                   include_in_schema=False)


# ========================================================= consultas SQL
# Anexos usados por um ticket: citados por anexoId, ou pelo endereço /api/anexos/<id>/arquivo (src de imagem,
# vídeo e arquivo, ou href de link), na descrição ou num comentário não excluído. {t} = apelido da tabela tickets.
_URL = "'^/api/anexos/([0-9]{{1,15}})/arquivo$'"
_REFS = f"""
    SELECT DISTINCT r.id FROM (
        SELECT {{t}}.descricao AS doc
        UNION ALL
        SELECT c.conteudo FROM comentarios c WHERE c.ticket_id = {{t}}.id AND c.excluido_em IS NULL
    ) d
    CROSS JOIN LATERAL (
        SELECT (v #>> '{{{{}}}}')::numeric::bigint AS id
          FROM jsonb_path_query(d.doc, 'lax $.**.anexoId ? (@.type() == "number" && @ >= 1 && @ < 1e15)') v
        UNION
        SELECT substring(btrim(v #>> '{{{{}}}}') FROM {_URL})::bigint
          FROM jsonb_path_query(d.doc, 'lax $.**.src ? (@.type() == "string")') v
        UNION
        SELECT substring(btrim(v #>> '{{{{}}}}') FROM {_URL})::bigint
          FROM jsonb_path_query(d.doc, 'lax $.**.href ? (@.type() == "string")') v
    ) r
    WHERE d.doc IS NOT NULL AND r.id IS NOT NULL
"""


def refs_sql(t: str = "t") -> str:
    return _REFS.format(t=t)


# Versão de um case: hash de tudo o que /tickets entrega sobre ele, menos a ordem (que muda ao renumerar a coluna).
# Nomes de usuários, labels e categorias não entram: chegam por /catalogos.
VERSAO_SQL = f"""md5(concat_ws('|',
    jsonb_build_array(t.projeto_id, t.numero, t.titulo, t.descricao, t.descricao_texto, t.status, t.categoria_id,
                      t.responsavel_id, t.criado_por, t.tarefas_feitas, t.tarefas_total, t.criado_em,
                      t.atualizado_em, t.concluido_em, t.ora_id)::text,
    (SELECT string_agg(tl.label_id::text, ',' ORDER BY tl.label_id) FROM ticket_labels tl WHERE tl.ticket_id = t.id),
    (SELECT string_agg(md5(jsonb_build_array(c.id, c.autor_id, c.conteudo, c.texto, c.criado_em, c.editado_em,
                                             c.ora_id)::text), ',' ORDER BY c.id)
       FROM comentarios c WHERE c.ticket_id = t.id AND c.excluido_em IS NULL),
    (SELECT string_agg(md5(jsonb_build_array(a.id, a.usuario_id, a.tipo, a.dados, a.criado_em)::text), ','
                       ORDER BY a.id)
       FROM atividades a WHERE a.ticket_id = t.id),
    (SELECT string_agg(md5(jsonb_build_array(x.id, x.ticket_id, x.comentario_id, x.nome_original, x.tipo_mime,
                                             x.tamanho, x.enviado_por, x.criado_em)::text), ',' ORDER BY x.id)
       FROM anexos x WHERE x.id IN ({refs_sql()}))
))"""


# ================================================================ arquivos
_somas: dict[tuple[str, int, int], str] = {}
_trava_somas = threading.Lock()


def sha256_arquivo(p: Path) -> str:
    """SHA-256 do arquivo, guardado em memória: anexos, fotos e ícones nunca são sobrescritos."""
    st = p.stat()
    chave = (str(p), st.st_size, st.st_mtime_ns)
    with _trava_somas:
        soma = _somas.get(chave)
    if soma is None:
        with p.open("rb") as f:
            soma = hashlib.file_digest(f, "sha256").hexdigest()
        with _trava_somas:
            _somas[chave] = soma
    return soma


def _arquivo(rel: str | None) -> Path | None:
    if not rel:
        return None
    try:
        p = arquivos.caminho_absoluto(rel)
    except HTTPException:
        return None
    return p if p.is_file() else None


def _soma(rel: str | None) -> str | None:
    p = _arquivo(rel)
    return sha256_arquivo(p) if p else None


def _mime_avatar(rel: str) -> str:
    ext = "." + rel.rsplit(".", 1)[-1].lower()
    return next((m for m, e in AVATAR_TIPOS.items() if e == ext or (ext == ".jpeg" and m == "image/jpeg")),
                "image/jpeg")


_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _validar_range(valor: str | None, tamanho: int) -> None:
    """Aceita um único intervalo (bytes=N-, bytes=N-M ou bytes=-N); o resto é 416."""
    if valor is None:
        return
    m = _RANGE.match(valor.strip())
    ok = bool(m) and bool(m.group(1) or m.group(2))
    if ok and m.group(1):
        ini = int(m.group(1))
        ok = ini < tamanho and (not m.group(2) or int(m.group(2)) >= ini)
    elif ok:
        ok = int(m.group(2)) > 0 and tamanho > 0
    if not ok:
        raise HTTPException(416, "Intervalo (Range) inválido.", headers={"Content-Range": f"bytes */{tamanho}"})


def _servir(rel: str, nome: str, mime: str, request: Request) -> FileResponse:
    p = _arquivo(rel)
    if p is None:
        raise HTTPException(404, "Arquivo não encontrado no servidor.")
    _validar_range(request.headers.get("range"), p.stat().st_size)
    soma = sha256_arquivo(p)
    return FileResponse(p, media_type=mime, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(nome, safe='')}",
        "ETag": f'"sha256-{soma}"',
        "X-Conteudo-SHA256": soma,
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "no-store",
    })


def _registro(modelo, id_: int):
    """Lê um registro numa sessão curta, para não prender uma conexão do banco durante um download longo."""
    with new_session() as s:
        obj = s.get(modelo, id_)
        if obj is not None:
            s.expunge(obj)
        return obj


# ============================================================ serialização
def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def _json(conteudo: dict) -> JSONResponse:
    return JSONResponse(conteudo, headers={"Cache-Control": "no-store"})


def _proximo(itens: list[dict], limite: int) -> tuple[list[dict], dict | None]:
    if len(itens) > limite:
        itens = itens[:limite]
        return itens, {"apos_id": itens[-1]["id"]}
    return itens, None


def _tickets_completos(db: Session, ids: list[int]) -> list[dict]:
    """Tickets vivos entre `ids`, em ordem de id, com comentários, anexos usados, histórico e versão."""
    if not ids:
        return []
    p = {"ids": ids}
    vivos = "(SELECT * FROM tickets WHERE id = ANY(:ids) AND excluido_em IS NULL)"
    linhas = db.execute(text(f"""
        SELECT t.id, t.projeto_id, t.numero, t.titulo, t.status, t.ordem, t.categoria_id, t.responsavel_id,
               t.criado_por, t.descricao, t.descricao_texto, t.tarefas_feitas, t.tarefas_total, t.criado_em,
               t.atualizado_em, t.concluido_em, t.ora_id, {VERSAO_SQL} AS versao
          FROM {vivos} t ORDER BY t.id"""), p).mappings().all()
    if not linhas:
        return []
    labels: dict[int, list[int]] = {}
    for tid, lid in db.execute(text(
            "SELECT ticket_id, label_id FROM ticket_labels WHERE ticket_id = ANY(:ids) ORDER BY ticket_id, label_id"), p):
        labels.setdefault(tid, []).append(lid)
    comentarios: dict[int, list[dict]] = {}
    for c in db.execute(text("""
            SELECT id, ticket_id, autor_id, conteudo, texto, criado_em, editado_em, ora_id FROM comentarios
             WHERE ticket_id = ANY(:ids) AND excluido_em IS NULL ORDER BY criado_em, id"""), p).mappings():
        comentarios.setdefault(c["ticket_id"], []).append({
            "id": c["id"], "autor_id": c["autor_id"], "conteudo": c["conteudo"], "texto": c["texto"],
            "criado_em": _iso(c["criado_em"]), "editado_em": _iso(c["editado_em"]), "ora_id": c["ora_id"],
        })
    atividades: dict[int, list[dict]] = {}
    for a in db.execute(text("""
            SELECT id, ticket_id, usuario_id, tipo, dados, criado_em FROM atividades
             WHERE ticket_id = ANY(:ids) ORDER BY criado_em, id"""), p).mappings():
        atividades.setdefault(a["ticket_id"], []).append({
            "id": a["id"], "usuario_id": a["usuario_id"], "tipo": a["tipo"], "dados": a["dados"],
            "criado_em": _iso(a["criado_em"]),
        })
    anexos: dict[int, list[dict]] = {}
    for x in db.execute(text(f"""
            SELECT t.id AS citado_em, x.id, x.ticket_id, x.comentario_id, x.nome_original, x.tipo_mime, x.tamanho,
                   x.caminho, x.enviado_por, x.criado_em
              FROM {vivos} t CROSS JOIN LATERAL ({refs_sql()}) r JOIN anexos x ON x.id = r.id
             ORDER BY t.id, x.id"""), p).mappings():
        anexos.setdefault(x["citado_em"], []).append({
            "id": x["id"], "ticket_id": x["ticket_id"], "comentario_id": x["comentario_id"],
            "nome": x["nome_original"], "tipo_mime": x["tipo_mime"], "tamanho": x["tamanho"],
            "sha256": _soma(x["caminho"]), "enviado_por": x["enviado_por"], "criado_em": _iso(x["criado_em"]),
            "url": f"{PREFIXO}/anexos/{x['id']}/arquivo",
        })
    return [{
        "id": t["id"], "projeto_id": t["projeto_id"], "numero": t["numero"], "titulo": t["titulo"],
        "status": t["status"], "ordem": t["ordem"], "categoria_id": t["categoria_id"],
        "responsavel_id": t["responsavel_id"], "criado_por": t["criado_por"], "label_ids": labels.get(t["id"], []),
        "descricao": t["descricao"], "descricao_texto": t["descricao_texto"],
        "tarefas": {"feitas": t["tarefas_feitas"], "total": t["tarefas_total"]},
        "criado_em": _iso(t["criado_em"]), "atualizado_em": _iso(t["atualizado_em"]),
        "concluido_em": _iso(t["concluido_em"]), "ora_id": t["ora_id"],
        "comentarios": comentarios.get(t["id"], []), "anexos": anexos.get(t["id"], []),
        "atividades": atividades.get(t["id"], []), "versao": t["versao"],
    } for t in linhas]


def _ler_ids(valor: str) -> list[int]:
    partes = [p.strip() for p in valor.split(",") if p.strip()]
    if not partes or not all(p.isdigit() and len(p) <= 15 for p in partes):
        raise HTTPException(422, "ids deve ser uma lista de números separados por vírgula.")
    ids = list(dict.fromkeys(int(p) for p in partes))
    if len(ids) > MAX_IDS:
        raise HTTPException(422, f"No máximo {MAX_IDS} ids por chamada.")
    return ids


# ================================================================= rotas
@router.get("/resumo")
def resumo(db: Session = Depends(leitura)):
    c = db.execute(text("""
        SELECT (SELECT count(*) FROM projetos) AS projetos,
               (SELECT count(*) FROM tickets WHERE excluido_em IS NULL) AS tickets,
               (SELECT count(*) FROM comentarios c JOIN tickets t ON t.id = c.ticket_id
                 WHERE c.excluido_em IS NULL AND t.excluido_em IS NULL) AS comentarios,
               (SELECT count(*) FROM atividades a JOIN tickets t ON t.id = a.ticket_id
                 WHERE t.excluido_em IS NULL) AS atividades,
               (SELECT count(*) FROM labels) AS labels,
               (SELECT count(*) FROM categorias) AS categorias,
               (SELECT count(*) FROM usuarios) AS usuarios,
               (SELECT count(*) FROM icones) AS icones""")).mappings().one()
    anexos, bytes_ = db.execute(text(f"""
        SELECT count(*), coalesce(sum(tamanho), 0) FROM anexos WHERE id IN (
            SELECT r.id FROM tickets t CROSS JOIN LATERAL ({refs_sql()}) r WHERE t.excluido_em IS NULL)""")).one()
    return _json({
        "api": "v1",
        "servidor_em": datetime.now(timezone.utc).isoformat(),
        "esquema": db.scalar(text("SELECT max(nome) FROM schema_migrations")),
        "contagens": {
            "projetos": c["projetos"], "tickets": c["tickets"], "comentarios": c["comentarios"],
            "anexos": anexos, "anexos_bytes": int(bytes_), "atividades": c["atividades"], "labels": c["labels"],
            "categorias": c["categorias"], "usuarios": c["usuarios"], "icones": c["icones"],
        },
    })


@router.get("/catalogos")
def catalogos(db: Session = Depends(leitura)):
    def linhas(sql: str):
        return db.execute(text(sql)).mappings().all()

    grupos_do_usuario: dict[int, list[int]] = {}
    for uid, gid in db.execute(text("SELECT usuario_id, grupo_id FROM grupo_usuarios ORDER BY usuario_id, grupo_id")):
        grupos_do_usuario.setdefault(uid, []).append(gid)

    usuarios = []
    for u in linhas("SELECT id, nome, login, email, ativo, criado_em, ultimo_acesso, avatar_caminho, ora_id "
                    "FROM usuarios ORDER BY id"):
        foto = _arquivo(u["avatar_caminho"])
        usuarios.append({
            "id": u["id"], "nome": u["nome"], "login": u["login"], "email": u["email"], "ativo": u["ativo"],
            "criado_em": _iso(u["criado_em"]), "ultimo_acesso": _iso(u["ultimo_acesso"]),
            "grupo_ids": grupos_do_usuario.get(u["id"], []), "ora_id": u["ora_id"],
            "avatar": {
                "url": f"{PREFIXO}/usuarios/{u['id']}/avatar", "tipo_mime": _mime_avatar(u["avatar_caminho"]),
                "tamanho": foto.stat().st_size, "sha256": sha256_arquivo(foto),
            } if foto else None,
        })

    return _json({
        "projetos": [{
            "id": p["id"], "nome": p["nome"], "descricao": p["descricao"], "arquivado": p["arquivado"],
            "proximo_numero": p["proximo_numero"], "icone": p["icone"], "icone_cor": p["icone_cor"],
            "criado_por": p["criado_por"], "criado_em": _iso(p["criado_em"]), "ora_id": p["ora_id"],
        } for p in linhas("SELECT * FROM projetos ORDER BY id")],
        "categorias": [{
            "id": c["id"], "nome": c["nome"], "icone": c["icone"], "cor": c["cor"], "ordem": c["ordem"],
            "ativa": c["ativa"],
        } for c in linhas("SELECT * FROM categorias ORDER BY id")],
        "labels": [{
            "id": l["id"], "nome": l["nome"], "cor": l["cor"], "criado_em": _iso(l["criado_em"]), "ora_id": l["ora_id"],
        } for l in linhas("SELECT * FROM labels ORDER BY id")],
        "usuarios": usuarios,
        "grupos": [{
            "id": g["id"], "nome": g["nome"], "descricao": g["descricao"], "sistema": g["sistema"],
            "permissoes": sorted(g["permissoes"] or []),
        } for g in linhas("SELECT * FROM grupos ORDER BY id")],
        "icones": [{
            "id": i["id"], "nome": i["nome"], "tipo_mime": i["tipo_mime"], "tamanho": i["tamanho"],
            "sha256": _soma(i["caminho"]), "url": f"{PREFIXO}/icones/{i['id']}/arquivo",
        } for i in linhas("SELECT * FROM icones ORDER BY id")],
        "favoritos": [{"usuario_id": f["usuario_id"], "projeto_id": f["projeto_id"]}
                      for f in linhas("SELECT * FROM favoritos ORDER BY usuario_id, projeto_id")],
    })


@router.get("/indice")
def indice(apos_id: int = Query(0, ge=0), limite: int = Query(1000, ge=1, le=5000), db: Session = Depends(leitura)):
    itens = [dict(r) for r in db.execute(text(f"""
        SELECT t.id, t.projeto_id, t.numero, t.status, t.ordem, {VERSAO_SQL} AS versao
          FROM (SELECT * FROM tickets WHERE excluido_em IS NULL AND id > :apos ORDER BY id LIMIT :lim) t
         ORDER BY t.id"""), {"apos": apos_id, "lim": limite + 1}).mappings()]
    itens, proximo = _proximo(itens, limite)
    return _json({"itens": itens, "proximo": proximo})


@router.get("/tickets")
def tickets(
    ids: str | None = Query(None, max_length=2000, description="Até 100 ids separados por vírgula"),
    apos_id: int = Query(0, ge=0),
    limite: int = Query(25, ge=1, le=MAX_IDS),
    db: Session = Depends(leitura),
):
    if ids is not None:
        pedidos = _ler_ids(ids)
        itens = _tickets_completos(db, pedidos)
        achados = {t["id"] for t in itens}
        return _json({"itens": itens, "nao_encontrados": [i for i in pedidos if i not in achados]})
    pagina = list(db.scalars(text(
        "SELECT id FROM tickets WHERE excluido_em IS NULL AND id > :apos ORDER BY id LIMIT :lim"),
        {"apos": apos_id, "lim": limite + 1}))
    itens, proximo = _proximo([{"id": i} for i in pagina], limite)
    return _json({"itens": _tickets_completos(db, [i["id"] for i in itens]), "proximo": proximo})


@router.get("/anexos/{anexo_id}/arquivo")
def arquivo_anexo(anexo_id: int, request: Request):
    a = _registro(Anexo, anexo_id)
    if a is None:
        raise HTTPException(404, "Anexo não encontrado.")
    return _servir(a.caminho, a.nome_original, a.tipo_mime, request)


@router.get("/icones/{icone_id}/arquivo")
def arquivo_icone(icone_id: int, request: Request):
    i = _registro(Icone, icone_id)
    if i is None:
        raise HTTPException(404, "Ícone não encontrado.")
    return _servir(i.caminho, i.nome + Path(i.caminho).suffix, i.tipo_mime, request)


@router.get("/usuarios/{usuario_id}/avatar")
def avatar(usuario_id: int, request: Request):
    u = _registro(Usuario, usuario_id)
    if u is None or not u.avatar_caminho:
        raise HTTPException(404, "Usuário sem foto.")
    return _servir(u.avatar_caminho, "avatar" + Path(u.avatar_caminho).suffix, _mime_avatar(u.avatar_caminho), request)


# ================================================================ registro
class RegistroExportacao:
    """Registra no log do serviço cada chamada à API ligada: IP, rota, status, bytes e duração."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        caminho = scope.get("path", "") if scope["type"] == "http" else ""
        if not (caminho == PREFIXO or caminho.startswith(PREFIXO + "/")) or not ligada():
            await self.app(scope, receive, send)
            return
        inicio = time.monotonic()
        estado = {"status": 0, "bytes": 0, "tamanho": 0}

        async def enviar(msg):
            if msg["type"] == "http.response.start":
                estado["status"] = msg["status"]
                for nome, valor in msg.get("headers", []):
                    if nome.lower() == b"content-length" and valor.isdigit():
                        estado["tamanho"] = int(valor)
            elif msg["type"] == "http.response.body":
                estado["bytes"] += len(msg.get("body", b""))
            await send(msg)

        try:
            await self.app(scope, receive, enviar)
        finally:
            consulta = scope.get("query_string", b"").decode("latin-1")
            rota = caminho + ("?" + consulta if consulta else "")
            ip = (scope.get("client") or ("-", 0))[0]
            log.info("exportacao ip=%s %s %s status=%s bytes=%s %.2fs", ip, scope.get("method"), rota[:300],
                     estado["status"], estado["bytes"] or estado["tamanho"], time.monotonic() - inicio)


def registrar(app: FastAPI) -> None:
    """Liga as rotas e o registro das chamadas no app (chamado por main.criar_app)."""
    app.include_router(router)
    app.add_middleware(RegistroExportacao)
    if not log.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
