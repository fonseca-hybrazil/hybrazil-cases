# Produção — 6. API de exportação (migração para a Knowledge Base)

O HyBrazil Cases vai virar a aba **Tickets** da Knowledge Base de outro sistema. Esse sistema roda em nuvem e copia os cases daqui por uma API própria para isso: `/api/export/v1`.

A especificação completa está no documento da migração, na parte B. Ele traz os formatos JSON, a sincronização incremental e um cliente de exemplo em Node. Este guia cobre só o lado do servidor: ligar, entregar o token, acompanhar e desligar.

## Resumo

| Item | Como funciona |
|---|---|
| O que faz | Só lê. Nenhuma rota altera dados. Não muda o banco, as telas nem o backup |
| Desligada por padrão | Sem token configurado, todas as rotas respondem 404, como se não existissem |
| Token | Aleatório, com 256 bits. Aparece uma única vez, na tela de quem o gerou. O `backend/.env` guarda só o SHA-256 dele |
| Validade | `EXPORT_VALIDO_ATE`, o último dia em que o token vale. Depois dele, a resposta é 401 |
| IPs | `EXPORT_IPS`, opcional: só esses IPs ou faixas são aceitos. Os demais recebem 403 |
| Tentativas | 20 tokens errados do mesmo IP em 10 minutos bloqueiam esse IP por 10 minutos (429) |
| Registro | Cada chamada vai para o log do serviço, com IP, rota, status, bytes e duração |

> **O token dá leitura de todos os cases, comentários e anexos.** Trate-o como uma senha de administrador.

## 1. Ligar

```bash
cd /opt/hybrazil-cases
sudo git pull
sudo bash scripts/producao/atualizar.sh                       # se o código ainda não tem a API
sudo bash scripts/producao/gerar-token-exportacao.sh --valido-ate 2027-03-31
```

O script:

1. gera o token;
2. grava o hash e a validade no `backend/.env`;
3. reinicia o serviço e confere se a API respondeu;
4. mostra o token na tela, só essa vez.

Opções:

| Opção | Para quê |
|---|---|
| `--valido-ate AAAA-MM-DD` | Último dia em que o token vale. Sem ela, vale por 60 dias. Sugestão: a data do corte mais 2 semanas |
| `--ips LISTA` | Aceita só esses IPs ou faixas, separados por vírgula. Exemplo: `203.0.113.7,198.51.100.0/24` |
| `--sem-ips` | Tira a restrição de IP |
| `--revogar` | Desliga a API (item 5) |

Sem `--ips` nem `--sem-ips`, a restrição que já está no `.env` continua valendo.

**Restrição de IP.** Peça à equipe do destino os IPs pelos quais o sistema deles sai para a internet. A restrição só funciona se o site recebe o IP real de quem chama. Para isso, o site precisa ter sido publicado com `--proxy <ip-do-pfsense>` e o `forwardfor` precisa estar ligado no HAProxy ([guia 3](03-servico-e-pfsense.md)). Sem isso, todas as chamadas parecem vir do pfSense. Nesse caso, faça a restrição no próprio HAProxy, com uma ACL para o caminho `/api/export/`.

## 2. Entregar o token

- Guarde o token num cofre de senhas e entregue à equipe do destino por um canal seguro.
- Nunca mande o token por e-mail, chat ou documento, nem o grave em código.
- No destino, ele fica numa variável de ambiente ou num cofre de segredos.
- Se ele vazar, gere outro (item 4). O antigo deixa de valer na mesma hora.

## 3. Testar de fora

De qualquer máquina com acesso ao domínio. O `read -rs` pede o token sem mostrá-lo na tela nem gravá-lo no histórico:

```bash
read -rs TOKEN
curl -s -H "Authorization: Bearer $TOKEN" https://<seu-dominio>/api/export/v1/resumo
```

A resposta traz as contagens:

```json
{"api":"v1","servidor_em":"…","esquema":"003_icones.sql","contagens":{"projetos":4,"tickets":2544,"comentarios":12384,"anexos":4129,"anexos_bytes":2172232699,"atividades":11306,"labels":175,"categorias":6,"usuarios":12,"icones":0}}
```

O destino deve ter esses mesmos números depois de cada sincronização.

## 4. Acompanhar, trocar ou prorrogar

Para ver as chamadas:

```bash
sudo journalctl -u hybrazil-cases --since today | grep exportacao
```

Cada chamada gera uma linha como esta:

```
exportacao ip=203.0.113.7 GET /api/export/v1/indice?apos_id=0&limite=5000 status=200 bytes=311586 0.94s
```

Repare em `status=401`, que indica token errado ou vencido, e em `status=429`, que indica IP bloqueado por excesso de tentativas. O token nunca aparece no log.

Para trocar o token ou prorrogar a validade, rode o `gerar-token-exportacao.sh` de novo com a data nova. Ele gera um token novo, e o anterior para de funcionar na hora. Entregue o novo à equipe do destino.

## 5. Desligar

Depois do corte e da semana em que o destino só gera relatórios:

```bash
sudo bash scripts/producao/gerar-token-exportacao.sh --revogar
```

O script apaga as linhas `EXPORT_*` do `backend/.env` e reinicia o serviço. A API volta a responder 404. Faça então um último backup ([guia 2](02-sistema-e-dados.md)).

## Rotas

Todas são `GET` e exigem o cabeçalho `Authorization: Bearer <token>`.

| Rota | O que entrega |
|---|---|
| `/api/export/v1/resumo` | Versão da API, hora do servidor, migração do banco e contagens |
| `/api/export/v1/catalogos` | Projetos, categorias, labels, usuários (sem senhas), grupos, ícones e favoritos |
| `/api/export/v1/indice?apos_id=&limite=` | Um item por case não excluído: id, projeto, número, status, ordem e `versao` (até 5.000 por página) |
| `/api/export/v1/tickets?ids=1,2,3` | Cases completos, até 100 por chamada; `nao_encontrados` lista os excluídos ou inexistentes |
| `/api/export/v1/tickets?apos_id=&limite=` | Todos os cases, em ordem de id (até 100 por página) |
| `/api/export/v1/anexos/{id}/arquivo` | O arquivo do anexo |
| `/api/export/v1/icones/{id}/arquivo` | A imagem de um ícone da biblioteca |
| `/api/export/v1/usuarios/{id}/avatar` | A foto de um usuário |

Os arquivos aceitam `Range` e `If-Range`, para retomar um download interrompido. Eles vêm com `ETag: "sha256-<hex>"` e com `X-Conteudo-SHA256`.

A `versao` de um case muda sempre que muda qualquer coisa que `/tickets` entrega sobre ele, menos a ordem na coluna. É por ela que o destino sabe o que baixar de novo.

## Peso no servidor

- Uma rodada sem mudanças baixa cerca de 340 KB (índice e catálogos) e ocupa o banco por 1 a 2 segundos, com os dados de hoje.
- O checksum de cada arquivo é calculado na primeira vez que ele é pedido e fica guardado na memória até o serviço reiniciar. Para um vídeo grande, a primeira resposta pode levar alguns segundos para começar.
- O gargalo da carga inicial (cerca de 2,1 GB) é a internet de saída da empresa.

## Testar no computador de desenvolvimento

Para ligar a API no site local (Windows), gere um token e o hash dele:

```powershell
backend\.venv\Scripts\python.exe -c "import secrets,hashlib; t=secrets.token_urlsafe(32); print('token:', t); print('EXPORT_TOKEN_SHA256=' + hashlib.sha256(t.encode()).hexdigest())"
```

Depois:

1. Ponha a linha `EXPORT_TOKEN_SHA256=…` no `backend\.env`.
2. Reinicie o site com `scripts\atualizar.ps1`.
3. Chame `http://localhost:8000/api/export/v1/resumo` com o cabeçalho `Authorization: Bearer <token>`.

Para desligar, apague a linha e reinicie de novo.

Os testes automáticos da API estão em `backend/tests/test_exportacao.py`.
