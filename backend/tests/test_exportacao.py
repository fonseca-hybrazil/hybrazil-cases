import hashlib
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import db
from app.config import get_settings
from app.routers import exportacao

from .conftest import doc

TOKEN = "token-de-teste-da-exportacao"
BASE = "/api/export/v1"
ROTAS = ["/resumo", "/catalogos", "/indice", "/tickets", "/tickets?ids=1", "/anexos/1/arquivo",
         "/icones/1/arquivo", "/usuarios/1/avatar"]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


@pytest.fixture(autouse=True)
def config_exportacao():
    s = get_settings()
    antes = (s.export_token_sha256, s.export_valido_ate, s.export_ips)
    s.export_token_sha256, s.export_valido_ate, s.export_ips = "", "", ""
    exportacao.reiniciar_estado()
    yield s
    s.export_token_sha256, s.export_valido_ate, s.export_ips = antes
    exportacao.reiniciar_estado()


@pytest.fixture
def exp(app, config_exportacao) -> TestClient:
    """Cliente da API de exportação, com a API ligada e o token certo."""
    config_exportacao.export_token_sha256 = hashlib.sha256(TOKEN.encode()).hexdigest()
    return TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})


def novo(c, projeto, titulo, **extra):
    r = c.post(f"/api/projetos/{projeto}/tickets", json={"titulo": titulo, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def anexar(c, ticket_id, nome="foto.png", dados=PNG, tipo="image/png"):
    r = c.post(f"/api/tickets/{ticket_id}/anexos", files={"arquivo": (nome, dados, tipo)})
    assert r.status_code == 201, r.text
    return r.json()


def com_imagem(a: dict, texto: str = "Veja") -> dict:
    return {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": texto}]},
        {"type": "image", "attrs": {"src": a["url"], "anexoId": a["id"]}},
    ]}


def versoes(exp) -> dict[int, str]:
    r = exp.get(f"{BASE}/indice")
    assert r.status_code == 200, r.text
    return {i["id"]: i["versao"] for i in r.json()["itens"]}


# ============================================================== acesso
def test_desligada_todas_as_rotas_respondem_404(app):
    c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    for rota in ROTAS:
        r = c.get(BASE + rota)
        assert r.status_code == 404, rota
        assert r.json() == {"detail": "Rota não encontrada."}


def test_token(app, exp, config_exportacao):
    assert exp.get(f"{BASE}/resumo").status_code == 200
    sem = TestClient(app)
    for cabecalho in ({}, {"Authorization": "Bearer errado"}, {"Authorization": f"Basic {TOKEN}"},
                      {"Authorization": "Bearer"}):
        r = sem.get(f"{BASE}/resumo", headers=cabecalho)
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer"), cabecalho
        assert r.json() == {"detail": "Token ausente ou inválido."}
    # o cookie de sessão de um usuário não serve para a exportação
    assert sem.get(f"{BASE}/resumo", headers={"Cookie": f"hyora_sessao={TOKEN}"}).status_code == 401

    # validade: vale até o fim do dia; data inválida conta como vencida
    config_exportacao.export_valido_ate = date.today().isoformat()
    assert exp.get(f"{BASE}/resumo").status_code == 200
    config_exportacao.export_valido_ate = (date.today() - timedelta(days=1)).isoformat()
    r = exp.get(f"{BASE}/resumo")
    assert r.status_code == 401 and r.json()["detail"] == "Token vencido."
    config_exportacao.export_valido_ate = "31/12/2026"
    assert exp.get(f"{BASE}/resumo").status_code == 401
    config_exportacao.export_valido_ate = ""

    # IPs permitidos (o TestClient não tem IP válido, então fica de fora)
    config_exportacao.export_ips = "10.0.0.0/8, 203.0.113.7"
    assert exp.get(f"{BASE}/resumo").status_code == 403
    config_exportacao.export_ips = ""
    assert exportacao.ip_permitido("10.1.2.3", "10.0.0.0/8, 203.0.113.7")
    assert exportacao.ip_permitido("203.0.113.7", "10.0.0.0/8, 203.0.113.7")
    assert not exportacao.ip_permitido("203.0.113.8", "10.0.0.0/8, 203.0.113.7")
    assert not exportacao.ip_permitido("10.1.2.3", "faixa-invalida")
    assert exportacao.ip_permitido("10.1.2.3", "")


def test_muitos_tokens_errados_bloqueiam_o_ip(app, exp):
    errado = TestClient(app, headers={"Authorization": "Bearer errado"})
    for _ in range(exportacao.MAX_FALHAS):
        assert errado.get(f"{BASE}/resumo").status_code == 401
    r = exp.get(f"{BASE}/resumo")  # mesmo com o token certo, o IP está bloqueado
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


def test_somente_leitura(exp):
    for rota in ("/resumo", "/tickets", "/catalogos"):
        assert exp.post(BASE + rota).status_code == 405
        assert exp.delete(BASE + rota).status_code == 405


# ============================================================ conteúdo
def test_resumo_catalogos_e_tickets(admin, ana, bruno, projeto, exp):
    lab = ana.post("/api/labels", json={"nome": "Modbus", "cor": "#3e63dd"}).json()
    cat = admin.get("/api/categorias").json()[0]
    assert ana.put(f"/api/projetos/{projeto}/favorito").status_code == 204
    t1 = novo(ana, projeto, "Inversor desarma", label_ids=[lab["id"]], categoria_id=cat["id"])
    foto = anexar(ana, t1["id"])
    planilha = anexar(ana, t1["id"], "medicoes.csv", b"tag;valor\nLT01;1,5\n", "text/csv")
    anexar(ana, t1["id"], "esquecido.png")  # enviado e nunca usado: não vai
    assert ana.patch(f"/api/tickets/{t1['id']}", json={"descricao": com_imagem(foto)}).status_code == 200
    link = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "medições", "marks": [{"type": "link", "attrs": {"href": planilha["url"]}}]}]}]}
    c1 = ana.post(f"/api/tickets/{t1['id']}/comentarios", json={"conteudo": link}).json()
    # descrição de outro ticket pode citar o anexo do t1
    t2 = novo(bruno, projeto, "Mesmo defeito", descricao=com_imagem(foto, "Igual ao outro"))
    # comentário excluído e ticket excluído ficam de fora
    apagado = anexar(ana, t1["id"], "apagado.png")
    c2 = ana.post(f"/api/tickets/{t1['id']}/comentarios", json={"conteudo": com_imagem(apagado)}).json()
    assert ana.delete(f"/api/comentarios/{c2['id']}").status_code == 204
    t3 = novo(admin, projeto, "Excluído")
    assert admin.delete(f"/api/tickets/{t3['id']}").status_code == 204

    r = exp.get(f"{BASE}/resumo")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    resumo = r.json()
    assert resumo["api"] == "v1" and resumo["esquema"] == "003_icones.sql"
    assert resumo["servidor_em"].endswith("+00:00")
    cont = resumo["contagens"]
    assert {k: cont[k] for k in ("projetos", "tickets", "comentarios", "anexos", "labels")} == \
           {"projetos": 1, "tickets": 2, "comentarios": 1, "anexos": 2, "labels": 1}
    assert cont["anexos_bytes"] == len(PNG) + len(b"tag;valor\nLT01;1,5\n")
    assert cont["usuarios"] == 4 and cont["categorias"] == len(admin.get("/api/categorias").json())

    cat_ = exp.get(f"{BASE}/catalogos").json()
    assert [p["nome"] for p in cat_["projetos"]] == ["Automação"]
    assert cat_["projetos"][0]["proximo_numero"] == 4
    assert [l["nome"] for l in cat_["labels"]] == ["Modbus"]
    assert {g["nome"] for g in cat_["grupos"]} == {"Administradores", "Usuários"}
    u = next(u for u in cat_["usuarios"] if u["login"] == "ana")
    assert set(u) == {"id", "nome", "login", "email", "ativo", "criado_em", "ultimo_acesso", "grupo_ids", "ora_id",
                      "avatar"}
    assert u["avatar"] is None and len(u["grupo_ids"]) == 1
    assert cat_["favoritos"] == [{"usuario_id": u["id"], "projeto_id": projeto}]

    idx = exp.get(f"{BASE}/indice").json()
    assert [i["id"] for i in idx["itens"]] == [t1["id"], t2["id"]] and idx["proximo"] is None
    assert set(idx["itens"][0]) == {"id", "projeto_id", "numero", "status", "ordem", "versao"}

    r = exp.get(f"{BASE}/tickets", params={"ids": f"{t2['id']},{t1['id']},{t3['id']},999"}).json()
    assert r["nao_encontrados"] == [t3["id"], 999]
    a, b = r["itens"]
    assert (a["id"], b["id"]) == (t1["id"], t2["id"])
    assert a["numero"] == 1 and a["label_ids"] == [lab["id"]] and a["categoria_id"] == cat["id"]
    assert a["descricao"]["content"][1]["attrs"]["anexoId"] == foto["id"]
    assert a["descricao_texto"].startswith("Veja") and a["tarefas"] == {"feitas": 0, "total": 0}
    assert [c["id"] for c in a["comentarios"]] == [c1["id"]]
    assert a["comentarios"][0]["texto"] == "medições" and a["comentarios"][0]["editado_em"] is None
    assert [x["nome"] for x in a["anexos"]] == ["foto.png", "medicoes.csv"]
    x = a["anexos"][0]
    assert x["sha256"] == hashlib.sha256(PNG).hexdigest() and x["url"] == f"{BASE}/anexos/{foto['id']}/arquivo"
    assert x["ticket_id"] == t1["id"] and x["tamanho"] == len(PNG)
    assert a["anexos"][1]["comentario_id"] is None  # citado só por link: não fica preso ao comentário
    assert [at["tipo"] for at in a["atividades"]][:2] == ["criou", "descricao"]
    assert a["criado_em"].endswith("+00:00") and a["versao"] == idx["itens"][0]["versao"]
    # o anexo do t1 citado na descrição do t2 vem junto com o t2
    assert [x["id"] for x in b["anexos"]] == [foto["id"]] and b["anexos"][0]["ticket_id"] == t1["id"]


def test_paginacao_e_parametros(admin, projeto, exp):
    ids = [novo(admin, projeto, f"t{i}")["id"] for i in range(5)]
    p1 = exp.get(f"{BASE}/indice", params={"limite": 2}).json()
    assert [i["id"] for i in p1["itens"]] == ids[:2] and p1["proximo"] == {"apos_id": ids[1]}
    p3 = exp.get(f"{BASE}/indice", params={"limite": 2, "apos_id": ids[3]}).json()
    assert [i["id"] for i in p3["itens"]] == ids[4:] and p3["proximo"] is None
    t = exp.get(f"{BASE}/tickets", params={"limite": 3}).json()
    assert [i["titulo"] for i in t["itens"]] == ["t0", "t1", "t2"] and t["proximo"] == {"apos_id": ids[2]}
    t = exp.get(f"{BASE}/tickets", params={"limite": 3, "apos_id": ids[2]}).json()
    assert len(t["itens"]) == 2 and t["proximo"] is None

    assert exp.get(f"{BASE}/tickets", params={"ids": ",".join(str(i) for i in range(1, 102))}).status_code == 422
    assert exp.get(f"{BASE}/tickets", params={"ids": "1,a"}).status_code == 422
    assert exp.get(f"{BASE}/tickets", params={"ids": ""}).status_code == 422
    assert exp.get(f"{BASE}/indice", params={"limite": 5001}).status_code == 422
    assert exp.get(f"{BASE}/tickets", params={"limite": 101}).status_code == 422


def test_versao_muda_com_cada_tipo_de_alteracao(admin, ana, projeto, exp):
    lab = ana.post("/api/labels", json={"nome": "Rede", "cor": "#3e63dd"}).json()
    outra = ana.post("/api/labels", json={"nome": "Redes", "cor": "#3e63dd"}).json()
    t = novo(ana, projeto, "Procedimento")
    vizinho = novo(ana, projeto, "Vizinho")
    tarefas = {"type": "doc", "content": [{"type": "taskList", "content": [
        {"type": "taskItem", "attrs": {"checked": False},
         "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Passo 1"}]}]}]}]}
    tid = t["id"]
    vistas: list[str] = []

    def mudou(acao: str) -> None:
        v = versoes(exp)
        assert v[tid] not in vistas, f"a versão não mudou depois de: {acao}"
        vistas.append(v[tid])

    def nao_mudou(acao: str) -> None:
        assert versoes(exp)[tid] == vistas[-1], f"a versão mudou depois de: {acao}"

    mudou("criar")
    ana.patch(f"/api/tickets/{tid}", json={"titulo": "Procedimento novo"}); mudou("título")
    ana.patch(f"/api/tickets/{tid}", json={"descricao": doc("Texto")}); mudou("descrição")
    ana.patch(f"/api/tickets/{tid}", json={"label_ids": [outra["id"]]}); mudou("label")
    c = ana.post(f"/api/tickets/{tid}/comentarios", json={"conteudo": tarefas}).json(); mudou("comentário novo")
    ana.post(f"/api/comentarios/{c['id']}/tarefas", json={"indice": 0, "feito": True}); mudou("tarefa marcada")
    ana.patch(f"/api/comentarios/{c['id']}", json={"conteudo": doc("Editado")}); mudou("comentário editado")
    ana.delete(f"/api/comentarios/{c['id']}"); mudou("comentário excluído")
    ana.post(f"/api/tickets/{tid}/mover", json={"status": "andamento"}); mudou("status")
    admin.post(f"/api/labels/{outra['id']}/mesclar", json={"destino_id": lab["id"]}); mudou("labels mescladas")
    a = anexar(ana, tid)
    ana.post(f"/api/tickets/{tid}/comentarios", json={"conteudo": com_imagem(a)}); mudou("anexo")

    # nomes de cadastros chegam por /catalogos, e a ordem vem no índice: a versão não muda
    admin.patch(f"/api/labels/{lab['id']}", json={"nome": "Rede industrial"}); nao_mudou("renomear label")
    ana.patch("/api/auth/perfil", json={"nome": "Outro nome"}); nao_mudou("renomear usuário")
    with db.engine().begin() as conn:
        conn.execute(text("UPDATE tickets SET ordem = ordem + 7 WHERE id = :id"), {"id": tid})
    nao_mudou("renumerar a ordem")
    novo(ana, projeto, "Outro ticket"); ana.patch(f"/api/tickets/{vizinho['id']}", json={"titulo": "x"})
    nao_mudou("mexer em outro ticket")

    # /tickets e /indice dão a mesma versão
    t_ = exp.get(f"{BASE}/tickets", params={"ids": str(tid)}).json()["itens"][0]
    assert t_["versao"] == vistas[-1] and t_["label_ids"] == [lab["id"]] and t_["status"] == "andamento"


# ============================================================== arquivos
def test_arquivo_checksum_e_retomada(admin, ana, projeto, exp):
    t = novo(ana, projeto, "Vídeo")
    dados = bytes(range(256)) * 40
    a = anexar(ana, t["id"], "ensaio de válvula.mp4", dados, "video/mp4")
    soma = hashlib.sha256(dados).hexdigest()
    url = f"{BASE}/anexos/{a['id']}/arquivo"

    r = exp.get(url)
    assert r.status_code == 200 and r.content == dados
    assert r.headers["content-type"] == "video/mp4"
    assert r.headers["content-length"] == str(len(dados)) and r.headers["accept-ranges"] == "bytes"
    assert r.headers["etag"] == f'"sha256-{soma}"' and r.headers["x-conteudo-sha256"] == soma
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''ensaio%20de%20v%C3%A1lvula.mp4"
    assert r.headers["x-content-type-options"] == "nosniff" and "sandbox" in r.headers["content-security-policy"]

    # retomada: o resto a partir do byte 1000
    r = exp.get(url, headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.content == dados[1000:]
    assert r.headers["content-range"] == f"bytes 1000-{len(dados) - 1}/{len(dados)}"
    r = exp.get(url, headers={"Range": "bytes=1000-", "If-Range": f'"sha256-{soma}"'})
    assert r.status_code == 206 and r.content == dados[1000:]
    # If-Range com outro arquivo: volta o arquivo inteiro
    r = exp.get(url, headers={"Range": "bytes=1000-", "If-Range": '"sha256-outro"'})
    assert r.status_code == 200 and r.content == dados
    for invalido in ("bytes=99999-", "bytes=10-5", "linhas=1-2", "bytes=-", "bytes=0-1,5-6"):
        r = exp.get(url, headers={"Range": invalido})
        assert r.status_code == 416, invalido
        assert r.json() == {"detail": "Intervalo (Range) inválido."}
        assert r.headers["content-range"] == f"bytes */{len(dados)}"

    assert exp.get(f"{BASE}/anexos/999999/arquivo").status_code == 404
    # arquivo apagado do disco: 404, e sha256 nulo em /tickets
    ana.patch(f"/api/tickets/{t['id']}", json={"descricao": com_imagem(a)})
    for p in (get_settings().upload_dir / "anexos").rglob("*.mp4"):
        p.unlink()
    assert exp.get(url).status_code == 404
    assert exp.get(f"{BASE}/tickets", params={"ids": str(t["id"])}).json()["itens"][0]["anexos"][0]["sha256"] is None


def test_icone_e_foto(admin, ana, exp):
    icone = admin.post("/api/icones", files={"arquivo": ("Usina.png", PNG, "image/png")}).json()
    assert ana.post("/api/auth/avatar", files={"arquivo": ("eu.png", PNG, "image/png")}).status_code == 200
    cat = exp.get(f"{BASE}/catalogos").json()
    i = cat["icones"][0]
    assert (i["nome"], i["tipo_mime"], i["sha256"]) == ("Usina", "image/png", hashlib.sha256(PNG).hexdigest())
    r = exp.get(i["url"])
    assert r.status_code == 200 and r.content == PNG and r.headers["x-conteudo-sha256"] == i["sha256"]
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''Usina.png"
    assert icone["id"] == i["id"]

    u = next(u for u in cat["usuarios"] if u["login"] == "ana")
    assert u["avatar"]["tipo_mime"] == "image/png" and u["avatar"]["tamanho"] == len(PNG)
    r = exp.get(u["avatar"]["url"])
    assert r.status_code == 200 and r.content == PNG and r.headers["etag"] == f'"sha256-{u["avatar"]["sha256"]}"'
    sem_foto = next(u for u in cat["usuarios"] if u["login"] == "chefe")
    assert sem_foto["avatar"] is None
    assert exp.get(f"{BASE}/usuarios/{sem_foto['id']}/avatar").status_code == 404
    assert exp.get(f"{BASE}/icones/999/arquivo").status_code == 404


def test_registra_cada_chamada_no_log(exp, caplog):
    with caplog.at_level("INFO", logger="hyora.exportacao"):
        exp.get(f"{BASE}/indice", params={"limite": 10})
        TestClient(exp.app).get(f"{BASE}/resumo")
    linhas = [r.getMessage() for r in caplog.records if r.name == "hyora.exportacao"]
    assert len(linhas) == 2
    assert "GET /api/export/v1/indice?limite=10 status=200 bytes=" in linhas[0]
    assert "status=401" in linhas[1] and TOKEN not in " ".join(linhas)
