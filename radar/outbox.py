"""Fila de saida do WhatsApp com validade.

- Relatorio: reenviado ate `ttl_relatorio_horas` (padrao 24 h), sempre rotulado com a hora original.
- Alerta urgente: validade curta (`ttl_alerta_min`, padrao 30 min). Depois disso so sai se a oferta for
  REVALIDADA na fonte (continua ativa e sem preco pior); senao e descartada com desfecho registrado.
  Alerta nunca e entregue como "ativo" sem essa checagem.
Nada e marcado enviado sem confirmacao do canal; nada e reenviado duas vezes.
S02: cada item e enviado com a chave 'outbox:<id>' (radar/envio.py). Resultado [incerto] (disparo sem confirmacao) tira o
item da fila com desfecho 'incerto_aguarda_reconciliacao': nem o laco nem a fila repetem. Falha comprovadamente anterior ao
disparo continua pendente, com tentativas + 1, sem criar item novo. S02-R1: `aplicar_reconciliacao` so promove a 'enviado' o
que a leitura do canal confirmou (comando `radar envio-reconciliar`); nunca devolve item incerto a fila.
S02-R2: o item guarda a identidade da entrega (`entrega`, a mesma chave do diario desde a origem). A promocao e a
recuperacao de queda consultam o diario por essa identidade, nunca so pelo texto. Item antigo sem identidade usa a chave
que a origem teria usado; na duvida continua bloqueado.
S02-R3: (1) a identidade vale nos DOIS sentidos: a origem adota o item antigo da fila (`adotar_legado`) e a fila adota a
chave da origem, herdando a prova (pendente ou confirmada) antes de qualquer disparo; ambiguidade (dois itens antigos iguais)
bloqueia. (2) toda gravacao de resultado e condicionada ao estado lido (compare-and-set): retorno atrasado nunca substitui
confirmacao mais recente e nunca deixa `enviado_em` com desfecho contraditorio. (3) confirmacao no diario e recuperada ANTES
de vencer ou esgotar, e disparo sem desfecho vira incerto, nunca expirado. (4) prazo do ciclo acabando nao gasta tentativa.
(5) confirmacao so vale com conta e destino compativeis (`envio.prova_compativel`).
S02-R4: (1) uma entrega tem uma identidade so, mesmo quando a origem usa chaves equivalentes para o mesmo alerta
(`alerta:<oferta>:<hash>` na varredura, `candidato:<id>` na prioridade): a fila e a origem reconhecem as duas como a mesma
entrega (`_equivalentes`). (2) decisao do Josemar: item antigo repetido perde a vez; o dono da prova (ou o mais antigo) segue
e as copias saem como `descartado_duplicata`, nunca como enviadas. (3) alerta vencido consulta o diario antes de revalidar:
confirmado nao e descartado; diario ilegivel conserva o item. (4) confirmacao contestada ao vivo nao e promovida offline.
S02-R5 (parecer da S02-R4): (1) a prova e contada entre TODOS os itens da mesma entrega (ja adotados, antigos e o diario das
chaves equivalentes) antes de escolher o dono: quem tem a prova nunca e descartado, prova herdada nunca sobrescreve outra, duas
provas distintas bloqueiam e item ja encerrado nao disputa a vez; copia descartada nao volta a ser enviada. (2) a equivalencia
`alerta:`/`candidato:` consulta o diario mesmo sem item na fila. (3) `[duplicado]` reaproveita o item descartado.
S02-R6 (parecer da S02-R5): (1) `_organizar` primeiro so LE e conta as provas distintas (inclusive sem item antigo e entre
chaves equivalentes); duas ou mais bloqueiam sem gravar nada. (2) a prova passa para a entrega ANTES de qualquer outra
gravacao e e relida; erro no diario bloqueia sem mudar identidade nem descartar. (3) o item ja enviado e, depois dele, quem
detinha a prova respondem pela entrega: nunca dois enviados com uma prova. (4) item descartado como copia so absorve um novo
`[duplicado]`; falha comum ou `[incerto]` da mesma entrega volta a ser item vivo da fila.
S02-R8 (parecer da S02-R7): (1) origem (`entregar`) e fila (`drenar`) reconferem equivalentes e situacao do item DENTRO do canal,
com a trava do envio, e junto do registro da tentativa (`envio.conferencia`). (2) sem banco ou sem as equivalentes nada dispara.
(3) linha encerrada depois de lida nao sai. (4) o fechamento organiza com qualquer prova e respeita o bloqueio. (5) toda
escrita passa por `_transacao`: falha desfaz.
S02-R9 (parecer da S02-R8): (1) a organizacao e a reconferencia usam tambem uma conexao nova (`_visao_atual`): cursor ou transacao
de leitura aberta por quem chama nao esconde o que outra execucao gravou. (2) o registro da `tentativa` no diario e o ponto sem
volta: o descarte por revalidacao le o diario sob a mesma trava e nao se conclui com disparo registrado. (3) alerta desligado nao
sai nem e recriado, mesmo com o descarte falhando (`alertas_ligados`, relido no disparo; `[item_retirado]`); relatorio segue.
(4) leitura parcial do diario nunca encerra um item: ele espera nova conferencia, sem sair vencido.
S02-R10 (parecer da S02-R9): (1) a referencia inicial da entrega e tomada por conexao nova (`referencia_entrega`) e a
reconferencia detecta retirada ocorrida depois do inicio em qualquer chave equivalente, mesmo que o item nao existisse antes;
descarte anterior ao inicio nao bloqueia oferta nova e legitima. (2) `enfileirar` rele sob `exclusao_estado` (pela visao atual)
se a entrega foi retirada desde o inicio da chamada; se foi, nao cria linha (falha comum sem descarte e `[incerto]` seguem).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import time
import sqlite3
from pathlib import Path
from typing import Any, Callable

from . import db, envio
from .db import agora

MAX_TENTATIVAS = 6
TTL_RELATORIO_H = 24.0
TTL_ALERTA_MIN = 30.0
# Desfechos que uma confirmacao comprovada ainda pode corrigir para 'enviado' (o retorno chegou depois do encerramento).
# S02-R5 (B1): copia descartada (`descartado_duplicata`) NAO e corrigivel: a prova pertence ao dono, nunca vira um segundo enviado.
_CORRIGIVEIS = (envio.DESFECHO_INCERTO, "expirado_ttl", "tentativas_esgotadas", "descartado_revalidacao",
                "descartado_alertas_desligados")
_TEM_DISPARO = envio.PENDENTE | envio.CONFIRMADOS | {envio.CONTESTADO}
_NAO_RETIRADOS = (None, "enviado", envio.DESFECHO_DUPLICATA, envio.DESFECHO_INCERTO)


def _fmt(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M:%S")


def _desfazer(con: sqlite3.Connection) -> None:
    rb = getattr(con, "rollback", None)
    if callable(rb):
        try:
            rb()
        except sqlite3.Error:
            pass


@contextlib.contextmanager
def _transacao(con: sqlite3.Connection):
    """Commit no fim; qualquer falha (inclusive no commit) desfaz, para um commit posterior nao confirmar o que falhou."""
    try:
        yield
        con.commit()
    except BaseException:
        _desfazer(con)
        raise


@contextlib.contextmanager
def _visao_atual(con: sqlite3.Connection):
    """Conexao nova para o mesmo arquivo. A de quem chama pode estar presa numa fotografia antiga (cursor ou `BEGIN` aberto no
    WAL), sem que `in_transaction` mostre. Banco em memoria e so desta conexao: usa ela mesma. LEVANTA sqlite3.Error."""
    arq = next((r[2] for r in con.execute("PRAGMA database_list").fetchall() if r[1] == "main"), "")
    if not arq:
        yield con
        return
    nova = db._conectar(Path(arq))
    try:
        yield nova
    finally:
        nova.close()


def enfileirar(
    con: sqlite3.Connection, texto: str, origem: str, erro: str, *, tipo: str = "relatorio",
    ttl_min: float | None = None, oferta_id: int | None = None, agora_dt: dt.datetime | None = None, entrega: str | None = None,
    alertas_ligados: Callable[[], bool] | None = None,
    referencia: dict[int, tuple[str | None, str | None]] | None = None,
) -> int:
    """Devolve o id do item, ou 0 quando o alerta nao entra na fila porque os alertas foram desligados ou a entrega foi
    retirada desde `referencia` (inicio desta chamada)."""
    agora_dt = agora_dt or dt.datetime.now()
    if ttl_min is None:
        ttl_min = TTL_ALERTA_MIN if tipo == "alerta" else TTL_RELATORIO_H * 60
    desfecho = envio.desfecho_na_fila(erro)
    with envio.exclusao_estado():
        # Sob a mesma trava do descarte: ou o desligamento e visto aqui, ou o descarte vera este item. O `[incerto]` ja disparou
        # e entra como registro bloqueado.
        if tipo == "alerta" and desfecho is None and alertas_ligados is not None and not alertas_ligados():
            return 0
        if desfecho is None and referencia is not None:
            with _visao_atual(con) as v:
                if _retirados(v, referencia, texto, tipo, origem, oferta_id, entrega):
                    return 0
        if entrega:   # a mesma entrega nao vira um segundo item (o relatorio repetido nao duplica a fila)
            # S02-R5 (B6): a copia ja descartada tambem conta, mas so para um novo `[duplicado]` (S02-R6, C3): falha comum ou
            # `[incerto]` da mesma entrega nunca e engolida pela linha descartada
            absorve = envio.DESFECHO_DUPLICATA if desfecho == envio.DESFECHO_DUPLICATA else envio.DESFECHO_INCERTO
            ant = con.execute("SELECT id, desfecho FROM outbox WHERE entrega = ? AND texto = ? AND (desfecho IS NULL OR desfecho IN (?, ?, 'enviado')) "
                              "ORDER BY id LIMIT 1", (entrega, texto, envio.DESFECHO_INCERTO, absorve)).fetchone()
            if ant:
                if desfecho and ant["desfecho"] is None:
                    # S02-R4 (A7): so grava se o item continua como foi lido; outra execucao pode ter confirmado no meio
                    with _transacao(con):
                        con.execute("UPDATE outbox SET desfecho = ?, ultimo_erro = ? WHERE id = ? AND enviado_em IS NULL AND desfecho IS NULL",
                                    (desfecho, erro[:300], ant["id"]))
                return int(ant["id"])
        with _transacao(con):
            cur = con.execute(
                "INSERT INTO outbox (criado_em, origem, texto, tentativas, ultimo_erro, tipo, expira_em, oferta_id, desfecho, entrega) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (_fmt(agora_dt), origem, texto, 0 if envio.sem_saldo(erro) else 1, erro[:300], tipo, _fmt(agora_dt + dt.timedelta(minutes=ttl_min)), oferta_id,
                 desfecho, entrega),
            )
        return int(cur.lastrowid)


def _fechar_com_diario(con: sqlite3.Connection, rows: list[sqlite3.Row], desfecho_final: str, motivo: str | None = None) -> int:
    """Antes de dar um item como vencido, esgotado ou descartado, organiza duplicidades/ambiguidades e consulta o diario:
    confirmacao compativel vira 'enviado' (nunca em mais de um item por prova), disparo sem desfecho (ou confirmacao sem
    prova compativel, ou contestada) vira 'incerto_aguarda_reconciliacao'; so o que nao tem nenhum disparo registrado recebe
    o desfecho final. Cada gravacao e condicionada ao estado lido sob `exclusao_estado`."""
    n = 0
    conta_h = envio.conta_esperada_h()
    with envio.exclusao_estado():
        for row in rows:
            atual = con.execute("SELECT * FROM outbox WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL", (row["id"],)).fetchone()
            if atual is None:
                continue
            # S02-R9: qualquer leitura que falhe deixa o item como esta, para nova conferencia (nunca encerra pela metade)
            try:
                chave_org = _destino_do_item(con, atual)
                lev = _levantar(con, chave_org, atual["texto"], atual["tipo"], atual["origem"], atual["oferta_id"])
            except (envio.DiarioIlegivel, OSError):
                continue
            # S02-R8: com qualquer prova (mesmo uma linha so, na chave equivalente) a entrega e organizada antes de fechar,
            # e o bloqueio da organizacao vale: o item fica como esta
            if len(lev["itens"]) > 1 or lev["provas"]:
                try:
                    bloqueio = _organizar(con, chave_org, atual["texto"], atual["tipo"], atual["origem"], atual["oferta_id"])[1]
                except (envio.DiarioIlegivel, OSError):
                    continue
                if bloqueio:
                    continue
                atual = con.execute("SELECT * FROM outbox WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL", (row["id"],)).fetchone()
                if atual is None:
                    continue
            ent_h = envio.hash_texto(atual["texto"])
            try:
                chave = _chave_do_item(con, atual)
                reg = envio.situacao(chave)
            except (envio.DiarioIlegivel, OSError):
                continue
            if envio.confirmada_offline(reg, chave, ent_h, conta_h):
                if _promover(con, atual["id"], None):
                    with _transacao(con):
                        con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=?", ("[confirmado] recuperado do diario antes de encerrar", atual["id"]))
                    n += 1
            elif reg and reg.get("estado") in _TEM_DISPARO:
                with _transacao(con):
                    cur = con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                                      (envio.DESFECHO_INCERTO, "[incerto] ha disparo no diario sem prova compativel; nada reenviado", atual["id"]))
                n += cur.rowcount
            else:
                with _transacao(con):
                    cur = con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=COALESCE(?, ultimo_erro) WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                                      (desfecho_final, motivo and motivo[:300], atual["id"]))
                n += cur.rowcount
    return n


def encerrar_vencidas(con: sqlite3.Connection, agora_dt: dt.datetime | None = None) -> int:
    """Relatorio vencido e descartado. Alerta vencido NAO e descartado aqui: depende da revalidacao. Antes de encerrar por
    validade ou por tentativas esgotadas o diario e consultado (ver `_fechar_com_diario`)."""
    agora_dt = agora_dt or dt.datetime.now()
    # estado contraditorio herdado (enviado_em preenchido com outro desfecho): a entrega ja saiu, vale o enviado
    with _transacao(con):
        con.execute("UPDATE outbox SET desfecho='enviado' WHERE enviado_em IS NOT NULL AND desfecho IS NOT 'enviado'")
    venc = con.execute("SELECT * FROM outbox WHERE enviado_em IS NULL AND desfecho IS NULL AND tipo='relatorio' AND expira_em < ?",
                       (_fmt(agora_dt),)).fetchall()
    n = _fechar_com_diario(con, venc, "expirado_ttl")
    esg = con.execute("SELECT * FROM outbox WHERE enviado_em IS NULL AND desfecho IS NULL AND tentativas >= ?", (MAX_TENTATIVAS,)).fetchall()
    return n + _fechar_com_diario(con, esg, "tentativas_esgotadas")


def pendentes(con: sqlite3.Connection, limite: int = 3, tipo: str | None = None, agora_dt: dt.datetime | None = None) -> list[sqlite3.Row]:
    encerrar_vencidas(con, agora_dt)
    sql = "SELECT * FROM outbox WHERE enviado_em IS NULL AND desfecho IS NULL"
    params: list[Any] = []
    if tipo:
        sql += " AND tipo = ?"
        params.append(tipo)
    sql += " ORDER BY id LIMIT ?"
    params.append(limite)
    return con.execute(sql, params).fetchall()


def descartar_alertas(con: sqlite3.Connection, motivo: str = "alertas desligados") -> int:
    """Descarta (com desfecho registrado) os ALERTAS ainda na fila. Relatorios nao sao tocados. Usado quando os alertas estao desligados
    ou sao desligados: alerta que esperava envio nao pode sair depois do kill switch. O que o diario mostra como ja entregue (ou
    com disparo sem desfecho) NAO e descartado: vira enviado ou incerto."""
    rows = con.execute("SELECT * FROM outbox WHERE tipo='alerta' AND enviado_em IS NULL AND desfecho IS NULL").fetchall()
    return _fechar_com_diario(con, rows, "descartado_alertas_desligados", motivo)


def contar_pendentes(con: sqlite3.Connection) -> int:
    return len(pendentes(con, limite=1000))


# ------------------------------------------------------------------ identidade da entrega
def _equivalentes(con: sqlite3.Connection, tipo: str, texto: str, origem: str | None, oferta_id: int | None) -> list[str]:
    """Todas as chaves com que a ORIGEM entrega este conteudo. Alerta: `candidato:<id>` (prioridade) e `alerta:<oferta>:<hash>`
    (varredura) sao a mesma entrega quando a oferta e o texto sao os mesmos (S02-R4, A3). Ordem estavel: candidatos primeiro."""
    h = envio.hash_texto(texto)
    if tipo == "alerta":
        if oferta_id is None:
            return []
        chaves: list[str] = []
        # S02-R8: tabela ausente tambem e erro (esquema danificado): sem as equivalentes nao se decide nada
        chaves += [f"candidato:{r[0]}" for r in con.execute(
            "SELECT id FROM candidatos_alerta WHERE oferta_id = ? AND mensagem = ? ORDER BY id", (oferta_id, texto))]
        return chaves + [f"alerta:{oferta_id}:{h}"]
    return [f"relatorio:{origem}:{h}"]


def _mesmo_conteudo(tipo: str) -> str:
    return "tipo='alerta' AND texto=? AND oferta_id IS ?" if tipo == "alerta" else "tipo!='alerta' AND texto=? AND origem=?"


def _params(tipo: str, texto: str, origem: str | None, oferta_id: int | None) -> tuple:
    return (texto, oferta_id) if tipo == "alerta" else (texto, origem)


def _chaves_de_origem(con: sqlite3.Connection, row: sqlite3.Row) -> list[str]:
    """Chaves que a ORIGEM pode ter usado para este item (so itens antigos, sem `entrega`)."""
    return _equivalentes(con, row["tipo"], row["texto"], row["origem"], row["oferta_id"])


def _chave_do_item(con: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Identidade da entrega do item, so para LER (encerrar, descartar). Item antigo (sem `entrega`): entre a chave propria e as
    que a origem teria usado, vale primeiro a que tem disparo sem desfecho (bloqueia), depois a que tem qualquer registro; sem
    registro, a da origem."""
    if row["entrega"]:
        return row["entrega"]
    proprias = f"outbox:{row['id']}"
    chaves = [proprias] + _chaves_de_origem(con, row)
    regs = {ch: envio.situacao(ch) for ch in chaves}      # LEVANTA DiarioIlegivel: leitura parcial nao escolhe chave
    for ch in chaves:
        if (regs[ch] or {}).get("estado") in envio.PENDENTE:
            return ch
    for ch in chaves:
        if regs[ch]:
            return ch
    return chaves[1] if len(chaves) > 1 else proprias


def _promover(con: sqlite3.Connection, oid: int, de: str | None) -> bool:
    with _transacao(con):
        cur = con.execute("UPDATE outbox SET desfecho='enviado', enviado_em=?, ultimo_erro=NULL WHERE id=? AND enviado_em IS NULL AND desfecho IS ?",
                          (agora(), oid, de))
    return cur.rowcount == 1


_VIGENTE = "(desfecho IS NULL OR desfecho IN (?, 'enviado') OR enviado_em IS NOT NULL)"


def _identidade(chave: str, reg: dict[str, Any]) -> str:
    """Identidade da prova de um registro com disparo: a mensagem, quando registrada; sem ela, a origem persistida
    (`origem_prova` / `item_fila`) ou a origem da cadeia `herdado_de` (com deteccao de ciclo, sem teto arbitrario)."""
    if reg.get("msg"):
        return f"msg:{reg['msg']}"
    if reg.get("origem_prova"):
        return str(reg["origem_prova"])
    vistos = {chave}
    while True:
        if reg.get("item_fila") is not None:
            return f"item:{reg['item_fila']}"
        ant = reg.get("herdado_de")
        if not ant or ant in vistos:
            return f"chave:{chave}"
        anterior = envio.situacao(ant)
        if not anterior:
            return f"chave:{ant}"
        if anterior.get("msg"):
            return f"msg:{anterior['msg']}"
        if anterior.get("origem_prova"):
            return str(anterior["origem_prova"])
        vistos.add(ant)
        chave, reg = ant, anterior


def _prova_no_diario(chave: str, ent_h: str) -> str | None:
    """Identidade da prova que o diario guarda para `chave` (disparo pendente, confirmado ou contestado deste conteudo). None
    sem disparo. LEVANTA DiarioIlegivel."""
    reg = envio.situacao(chave)
    if not reg or reg.get("estado") not in _TEM_DISPARO or not envio.mesma_entrega(reg, chave, ent_h):
        return None
    return _identidade(chave, reg)


def _original(chave: str) -> bool:
    """O registro de `chave` e da propria chave (nao foi copiado de outra)? LEVANTA DiarioIlegivel."""
    reg = envio.situacao(chave) or {}
    return not reg.get("herdado_de")


def _itens_da_entrega(con: sqlite3.Connection, texto: str, tipo: str, origem: str | None,
                      oferta_id: int | None, chaves) -> list[sqlite3.Row]:
    """Consulta unica de itens vigentes da entrega (adotados e antigos sem identidade), evitando split-read entre tabelas."""
    chaves_u = sorted(set(chaves))
    if chaves_u:
        marcas = ",".join("?" * len(chaves_u))
        where_entrega = f"(entrega IS NULL OR entrega IN ({marcas}))"
        params_entrega: tuple = tuple(chaves_u)
    else:
        where_entrega = "entrega IS NULL"
        params_entrega = ()
    return con.execute(
        f"SELECT * FROM outbox WHERE {where_entrega} AND {_mesmo_conteudo(tipo)} AND {_VIGENTE} ORDER BY id",
        (*params_entrega, *_params(tipo, texto, origem, oferta_id), envio.DESFECHO_INCERTO),
    ).fetchall()


def _prova_do_item(row: sqlite3.Row) -> str | None:
    """O que o proprio item diz: 'confirmado', 'pendente' ou None."""
    if row["enviado_em"] is not None or row["desfecho"] == "enviado":
        return "confirmado"
    if row["desfecho"] == envio.DESFECHO_INCERTO:
        return "pendente"
    return None


def _enviado(row: sqlite3.Row) -> bool:
    return row["enviado_em"] is not None or row["desfecho"] == "enviado"


def _descartar_copia(con: sqlite3.Connection, oid: int, motivo: str, *, commitar: bool = True) -> None:
    if commitar:
        with _transacao(con):
            _descartar_copia(con, oid, motivo, commitar=False)
        return
    con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND (desfecho IS NULL OR desfecho = ?)",
                (envio.DESFECHO_DUPLICATA, f"[{envio.DUPLICADO}] {motivo}"[:300], oid, envio.DESFECHO_INCERTO))


def _bloquear(con: sqlite3.Connection, oid: int, motivo: str, *, commitar: bool = True) -> None:
    if commitar:
        with _transacao(con):
            _bloquear(con, oid, motivo, commitar=False)
        return
    con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                (envio.DESFECHO_INCERTO, f"[{envio.INCERTO}] {motivo}"[:300], oid))


_COPIA = "copia de item repetido; a entrega pertence ao item com a prova (ou ao mais antigo), nada enviado"
_AMBIGUA = "itens repetidos com mais de uma prova; identidade ambigua, nada reenviado"
_SEM_DIARIO = "diario de envio indisponivel ao passar a prova para a entrega; nada gravado, nada enviado"
_BANCO_INDISPONIVEL = "banco de dados indisponivel ao organizar a entrega; nada enviado"


def _levantar(con: sqlite3.Connection, chave: str, texto: str, tipo: str, origem: str | None,
              oferta_id: int | None) -> dict[str, Any]:
    """Fase de LEITURA de `_organizar` (nada e gravado): consulta unica no SQLite seguida de leitura fresca do diario.
    LEVANTA DiarioIlegivel ou sqlite3.Error."""
    ent_h = envio.hash_texto(texto)
    chaves = list(dict.fromkeys([chave, *_equivalentes(con, tipo, texto, origem, oferta_id)]))
    rows = _itens_da_entrega(con, texto, tipo, origem, oferta_id, chaves)
    no_diario = {k: _prova_no_diario(k, ent_h) for k in chaves}
    itens: list[dict[str, Any]] = []
    for r in rows:
        adotado = r["entrega"] is not None
        chave_item = r["entrega"] if adotado else f"outbox:{r['id']}"
        p = no_diario[chave_item] if adotado and chave_item in no_diario else _prova_no_diario(chave_item, ent_h)
        fonte = ("chave", chave_item) if p else None
        original = (bool(p) and _original(chave_item)) if adotado else bool(p)
        if not p and _prova_do_item(r):
            p, fonte, original = f"item:{r['id']}", ("item", r), True
        itens.append({"row": r, "adotado": adotado, "prova": p, "fonte": fonte, "original": original})
    provas = {p for p in no_diario.values() if p} | {i["prova"] for i in itens if i["prova"]}
    return {"ent_h": ent_h, "chaves": chaves, "no_diario": no_diario, "itens": itens, "provas": provas}


def _passar_prova(chave: str, prova: str, lev: dict[str, Any]) -> bool:
    """Garante que `chave` guarda `prova` no diario sob `exclusao_estado`, copiando-a de onde ela esta.
    So devolve True se, RELIDA, a chave mostra exatamente essa prova."""
    ent_h = lev["ent_h"]
    with envio.exclusao_estado():
        try:
            if _prova_no_diario(chave, ent_h) == prova:
                return True
            fonte = next((("chave", k) for k, p in lev["no_diario"].items() if p == prova and k != chave), None) \
                or next((i["fonte"] for i in lev["itens"] if i["prova"] == prova and i["fonte"]), None)
            if fonte is None:
                return False
            if fonte[0] == "chave":
                envio.herdar(chave, fonte[1], ent_h)
            else:
                r = fonte[1]
                estado = "confirmado" if _prova_do_item(r) == "confirmado" else "incerto"
                envio.marcar_se_sem_disparo(
                    chave, estado, via="fila_antiga", item_fila=int(r["id"]), origem_prova=f"item:{int(r['id'])}",
                    ent_h=ent_h, hash_texto=ent_h,
                    motivo=None if estado == "confirmado" else "item antigo da fila sem referencia da mensagem",
                )
            return _prova_no_diario(chave, ent_h) == prova
        except (envio.DiarioIlegivel, OSError):
            return False


def _organizar(con: sqlite3.Connection, chave: str, texto: str, tipo: str, origem: str | None,
               oferta_id: int | None) -> tuple[int | None, tuple[bool, str] | None]:
    """Organiza pela conexao de quem chama e confirma pela visao atual do banco (S02-R9): so libera quando as duas liberam."""
    with envio.exclusao_estado():
        feito = _organizar_em(con, chave, texto, tipo, origem, oferta_id)
        if feito[1]:
            return feito
        with _visao_atual(con) as atual:
            return feito if atual is con else _organizar_em(atual, chave, texto, tipo, origem, oferta_id)


def _organizar_em(con: sqlite3.Connection, chave: str, texto: str, tipo: str, origem: str | None,
                  oferta_id: int | None) -> tuple[int | None, tuple[bool, str] | None]:
    """Uma entrega, um dono (decisao do Josemar, S02-R4; S02-R5..R7). Serializada por `exclusao_estado` com consulta unica e
    transacao SQLite atomica (commit unico + rollback em falha)."""
    with envio.exclusao_estado():
        lev = _levantar(con, chave, texto, tipo, origem, oferta_id)
        itens, provas = lev["itens"], lev["provas"]
        if len(provas) > 1:
            try:
                for i in itens:
                    _bloquear(con, i["row"]["id"], _AMBIGUA, commitar=False)
                if itens:
                    con.commit()
            except BaseException:
                _desfazer(con)
                raise
            return None, envio.resultado(envio.INCERTO, _AMBIGUA)
        prova = next(iter(provas), None)
        if prova and not _passar_prova(chave, prova, lev):
            return None, envio.resultado(envio.ANTES_ENTER, _SEM_DIARIO)
        if not itens:
            return None, None
        dono = min(itens, key=lambda i: (not _enviado(i["row"]), not (i["prova"] and i["original"]), not i["prova"],
                                         not i["adotado"], i["row"]["id"]))
        r = dono["row"]
        alterou = len(itens) > 1 or r["entrega"] != chave
        try:
            for i in itens:
                if i is not dono:
                    _descartar_copia(con, i["row"]["id"], _COPIA, commitar=False)
            if r["entrega"] != chave:
                cur = con.execute("UPDATE outbox SET entrega=? WHERE id=? AND entrega IS ?", (chave, r["id"], r["entrega"]))
                if cur.rowcount != 1:
                    _desfazer(con)
                    return None, envio.resultado(envio.ANTES_ENTER, "item da fila mudou durante a organizacao; nada enviado")
            if alterou:
                con.commit()
        except BaseException:
            _desfazer(con)
            raise
        return int(r["id"]), None


def adotar_legado(con: sqlite3.Connection | None, *, texto: str, origem: str, tipo: str, entrega: str, oferta_id: int | None = None) -> tuple[bool, str] | None:
    """A origem vai entregar `entrega`. Antes de qualquer disparo, organiza a entrega (ver `_organizar`). Fail-closed: erro de
    estado ocupado, banco ou diario bloqueia o disparo com motivo recuperavel, nunca devolvendo None em erro."""
    if con is None:
        return envio.resultado(envio.ANTES_ENTER, f"{_BANCO_INDISPONIVEL}: fila nao verificavel")
    try:
        return _organizar(con, entrega, texto, tipo, origem, oferta_id)[1]
    except envio.EstadoOcupado:
        return envio.resultado(envio.POSSE, "estado de envio ocupado por outro processo; nada enviado")
    except sqlite3.Error as exc:
        _desfazer(con)
        return envio.resultado(envio.ANTES_ENTER, f"{_BANCO_INDISPONIVEL} ({type(exc).__name__})")
    except (envio.DiarioIlegivel, OSError):
        return envio.resultado(envio.ANTES_ENTER, _SEM_DIARIO)


def _estado_entrega(con: sqlite3.Connection, texto: str, tipo: str, origem: str | None, oferta_id: int | None,
                    entrega: str | None = None) -> dict[int, tuple[str | None, str | None]]:
    """Mapa id -> (desfecho, enviado_em) de todas as linhas da mesma entrega (conteudo e chaves equivalentes)."""
    chaves = list(dict.fromkeys(([entrega] if entrega else []) + _equivalentes(con, tipo, texto, origem, oferta_id)))
    if chaves:
        marcas = ",".join("?" * len(chaves))
        rows = con.execute(
            f"SELECT id, desfecho, enviado_em FROM outbox WHERE ({_mesmo_conteudo(tipo)}) OR entrega IN ({marcas})",
            (*_params(tipo, texto, origem, oferta_id), *chaves),
        ).fetchall()
    else:
        rows = con.execute(
            f"SELECT id, desfecho, enviado_em FROM outbox WHERE {_mesmo_conteudo(tipo)}",
            _params(tipo, texto, origem, oferta_id),
        ).fetchall()
    return {int(r["id"]): (r["desfecho"], r["enviado_em"]) for r in rows}


def referencia_entrega(con: sqlite3.Connection | None, *, texto: str, origem: str, tipo: str,
                       entrega: str | None = None, oferta_id: int | None = None) -> dict[int, tuple[str | None, str | None]]:
    """Fotografia inicial da entrega obtida por conexao nova (S02-R10), imune a cursor ou transacao antiga de quem chama."""
    if con is None:
        return {}
    with _visao_atual(con) as v:
        return _estado_entrega(v, texto, tipo, origem, oferta_id, entrega)


def _aberto(con: sqlite3.Connection, oid: int) -> bool:
    r = con.execute("SELECT desfecho, enviado_em FROM outbox WHERE id=?", (oid,)).fetchone()
    return r is not None and r["desfecho"] is None and r["enviado_em"] is None


def _retirados(con: sqlite3.Connection, antes: dict[int, tuple[str | None, str | None]] | list[int],
               texto: str | None = None, tipo: str | None = None, origem: str | None = None,
               oferta_id: int | None = None, entrega: str | None = None) -> bool:
    """Houve retirada da entrega (kill switch, validade, revalidacao) depois da fotografia inicial `antes`?
    Com `dict`, detecta tanto item que estava aberto e foi retirado/removido quanto item novo (em qualquer chave equivalente)
    criado e descartado depois do inicio desta chamada; descarte ja presente em `antes` nao bloqueia oferta nova."""
    if isinstance(antes, dict):
        agora_est = _estado_entrega(con, texto or "", tipo or "relatorio", origem, oferta_id, entrega)
        for oid, (desf_a, env_a) in antes.items():
            if desf_a is None and env_a is None:
                est_n = agora_est.get(oid)
                if est_n is None or (est_n[1] is None and est_n[0] not in _NAO_RETIRADOS):
                    return True
        for oid, (desf_n, env_n) in agora_est.items():
            if env_n is None and desf_n not in _NAO_RETIRADOS:
                desf_a, _env_a = antes.get(oid, (None, None))
                if desf_a != desf_n:
                    return True
        return False
    for oid in antes:
        r = con.execute("SELECT desfecho FROM outbox WHERE id=?", (oid,)).fetchone()
        if r is None or r["desfecho"] not in _NAO_RETIRADOS:
            return True
    return False


_SAIU_DA_FILA = "item saiu da fila antes do disparo; nada enviado"
_DESLIGADOS = "alertas desligados antes do disparo; nada enviado"


def _desligado(tipo: str, alertas_ligados: Callable[[], bool] | None) -> bool:
    return tipo == "alerta" and alertas_ligados is not None and not alertas_ligados()


def entregar(con: sqlite3.Connection | None, enviar_fn: Callable[[str], tuple[bool, str]], *, texto: str, origem: str, tipo: str,
             entrega: str, oferta_id: int | None = None, alertas_ligados: Callable[[], bool] | None = None,
             referencia: dict[int, tuple[str | None, str | None]] | None = None) -> tuple[bool, str]:
    """Rota da ORIGEM: organiza a entrega, chama o canal e reconfere tudo dentro dele, no ponto do disparo (S02-R8..R10). Sem banco
    ou sem poder conferir a fila e as equivalentes, nada e disparado."""
    if con is None:
        return envio.resultado(envio.ANTES_ENTER, f"{_BANCO_INDISPONIVEL}: fila nao verificavel")
    args = {"texto": texto, "origem": origem, "tipo": tipo, "entrega": entrega, "oferta_id": oferta_id}
    if referencia is None:
        try:
            antes = referencia_entrega(con, **args)
        except sqlite3.Error as exc:
            return envio.resultado(envio.ANTES_ENTER, f"{_BANCO_INDISPONIVEL} ({type(exc).__name__})")
    else:
        antes = referencia
    bloqueio = adotar_legado(con, **args)
    if bloqueio:
        return bloqueio

    def retirado(v: sqlite3.Connection) -> tuple[bool, str] | None:
        if _desligado(tipo, alertas_ligados):
            return envio.resultado(envio.RETIRADO, _DESLIGADOS)
        return envio.resultado(envio.RETIRADO, _SAIU_DA_FILA) if _retirados(v, antes, texto, tipo, origem, oferta_id, entrega) else None

    def reconferir() -> tuple[bool, str] | None:
        with _visao_atual(con) as v:
            return adotar_legado(v, **args) or retirado(v)

    with envio.conferencia(reconferir):
        ok, info = envio.chamar(enviar_fn, texto, entrega)
    if not ok and tipo == "alerta" and envio.codigo(info) not in (envio.INCERTO, envio.DUPLICADO):
        # o canal pode ter desistido (posse, sessao, prazo) sem chegar a conferir: o item retirado na espera nao e recriado
        try:
            with _visao_atual(con) as v:
                return retirado(v) or (ok, info)
        except (sqlite3.Error, OSError):
            pass
    return ok, info


def _destino_do_item(con: sqlite3.Connection, row: sqlite3.Row) -> str:
    if row["entrega"]:
        return row["entrega"]
    chaves = _chaves_de_origem(con, row)
    return next((c for c in chaves if envio.situacao(c)), chaves[0] if chaves else f"outbox:{row['id']}")


def _resolver_chave(con: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, tuple[bool, str] | None]:
    """Chave da entrega do item para a drenagem e a reconciliacao, ja organizada sob `exclusao_estado`."""
    destino = row["entrega"] or f"outbox:{row['id']}"
    try:
        with envio.exclusao_estado():
            destino = _destino_do_item(con, row)
            dono, bloqueio = _organizar(con, destino, row["texto"], row["tipo"], row["origem"], row["oferta_id"])
            if bloqueio:
                return destino, bloqueio
            if dono is not None and dono != row["id"]:
                atual = con.execute("SELECT desfecho, enviado_em FROM outbox WHERE id=?", (row["id"],)).fetchone()
                if atual is not None and atual["enviado_em"] is None and atual["desfecho"] in (None, envio.DESFECHO_DUPLICATA):
                    _descartar_copia(con, row["id"], _COPIA)
                    return destino, envio.resultado(envio.DUPLICADO, "copia de item repetido descartada; a entrega pertence a outro item, nada enviado")
            return destino, None
    except envio.EstadoOcupado:
        return destino, envio.resultado(envio.POSSE, "estado de envio ocupado por outro processo; item conservado na fila")
    except sqlite3.Error as exc:
        _desfazer(con)
        return destino, envio.resultado(envio.ANTES_ENTER, f"{_BANCO_INDISPONIVEL} ({type(exc).__name__})")
    except (envio.DiarioIlegivel, OSError):
        return destino, envio.resultado(envio.ANTES_ENTER, "diario de envio ilegivel; item conservado na fila, nada enviado")


def _gravar_resultado(con: sqlite3.Connection, row: sqlite3.Row, ok: bool, info: str) -> None:
    """Grava o desfecho da entrega SO se o item continua como foi lido: retorno atrasado nunca substitui uma confirmacao mais
    recente nem deixa `enviado_em` com desfecho contraditorio. Confirmacao comprovada corrige um encerramento feito no meio
    (descarte por revalidacao, alertas desligados, validade)."""
    oid = row["id"]
    with envio.exclusao_estado(), _transacao(con):
        if ok:
            marcas = ",".join("?" * len(_CORRIGIVEIS))
            con.execute(f"UPDATE outbox SET enviado_em=?, ultimo_erro=NULL, desfecho='enviado' WHERE id=? AND enviado_em IS NULL "
                        f"AND (desfecho IS NULL OR desfecho IN ({marcas}))", (agora(), oid, *_CORRIGIVEIS))
        elif envio.e_incerto(info):
            con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                        (envio.DESFECHO_INCERTO, info[:300], oid))
        elif envio.codigo(info) == envio.DUPLICADO:
            con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                        (envio.DESFECHO_DUPLICATA, info[:300], oid))
        elif envio.codigo(info) == envio.RETIRADO:
            pass                # nada saiu e nao foi tentativa: o item fica como o descarte (ou a fila) o deixou
        elif envio.sem_saldo(info):
            con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL", (info[:300], oid))
        else:
            con.execute("UPDATE outbox SET tentativas = tentativas + 1, ultimo_erro = ? WHERE id = ? AND enviado_em IS NULL AND desfecho IS NULL",
                        (info[:300], oid))


def _recuperar_do_diario(con: sqlite3.Connection, row: sqlite3.Row, chave: str) -> bool:
    """Canal indisponivel (aba ocupada, sessao fora): a fila ainda pode registrar a entrega que o diario ja confirmou, desde que a
    conta bata com a configuracao, o destino esteja registrado e a confirmacao nao tenha sido contestada ao vivo. So atualiza a
    fila; nunca dispara."""
    try:
        reg = envio.situacao(chave)
    except envio.DiarioIlegivel:
        return False
    if envio.confirmada_offline(reg, chave, envio.hash_texto(row["texto"]), envio.conta_esperada_h()):
        return _promover(con, row["id"], None)
    return False


def _descartar_revalidacao(con: sqlite3.Connection, row: sqlite3.Row, chave: str, motivo: str) -> str:
    """Resposta negativa da revalidacao. A `tentativa` e gravada no diario sob a mesma trava: com disparo registrado (em curso
    noutra execucao) o descarte nao se conclui; sem ele, conclui e a outra execucao o ve ao reconferir. Nada externo aqui."""
    try:
        with envio.exclusao_estado():
            if _levantar(con, chave, row["texto"], row["tipo"], row["origem"], row["oferta_id"])["provas"]:
                return f"[{envio.ANTES_ENTER}] ha tentativa registrada para este item; descarte nao aplicado, nada enviado"
            with _transacao(con):
                cur = con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                                  ("descartado_revalidacao", motivo[:300], row["id"]))
            return f"descartado: {motivo}" if cur.rowcount else f"[{envio.RETIRADO}] {_SAIU_DA_FILA}"
    except (envio.DiarioIlegivel, OSError):
        return f"[{envio.ANTES_ENTER}] diario de envio ilegivel; item conservado na fila, nada enviado"


def _a_drenar(con: sqlite3.Connection, limite: int, agora_dt: dt.datetime, so_relatorios: bool) -> list[sqlite3.Row]:
    """Itens que podem sair agora. O vencido ou esgotado que `encerrar_vencidas` nao pode conferir continua aberto, mas nao sai
    nem ocupa a vez dos elegiveis."""
    encerrar_vencidas(con, agora_dt)
    return con.execute(
        "SELECT * FROM outbox WHERE enviado_em IS NULL AND desfecho IS NULL AND tentativas < ? AND (tipo = 'alerta' OR expira_em IS NULL "
        "OR expira_em >= ?)" + (" AND tipo != 'alerta'" if so_relatorios else "") + " ORDER BY id LIMIT ?",
        (MAX_TENTATIVAS, _fmt(agora_dt), limite)).fetchall()


def drenar(
    con: sqlite3.Connection,
    enviar_fn: Callable[[str], tuple[bool, str]],
    limite: int = 3,
    *,
    revalidar: Callable[[int], tuple[bool, str]] | None = None,
    agora_dt: dt.datetime | None = None,
    alertas_ligados: Callable[[], bool] | None = None,
) -> list[tuple[int, bool, str]]:
    """Tenta entregar a fila, do mais antigo ao mais novo. `revalidar(oferta_id) -> (ativa, motivo)` e exigido
    para alerta vencido; sem ele (ou com resposta negativa/erro) o alerta vencido e descartado. S02-R4 (A4): antes da
    revalidacao o diario e consultado; entrega ja disparada (confirmada, sem desfecho ou contestada) so e LIDA, nunca
    descartada nem revalidada, e diario ilegivel conserva o item. S02-R9: com `alertas_ligados` dizendo nao, so relatorio sai; a
    chave geral e relida no ponto do disparo."""
    agora_dt = agora_dt or dt.datetime.now()
    resultados: list[tuple[int, bool, str]] = []
    for row in _a_drenar(con, limite, agora_dt, _desligado("alerta", alertas_ligados)):
        base = texto = row["texto"]
        hora = str(row["criado_em"])[11:16]
        saiu = (int(row["id"]), False, f"[{envio.RETIRADO}] {_SAIU_DA_FILA}")
        if not _aberto(con, row["id"]):          # S02-R8: a linha em memoria envelheceu (ex.: descarte ja concluido)
            resultados.append(saiu)
            continue
        chave, bloqueio = _resolver_chave(con, row)
        if bloqueio:
            resultados.append((int(row["id"]), False, bloqueio[1]))
            continue
        if not _aberto(con, row["id"]):
            resultados.append(saiu)
            continue
        resta = envio.restante()
        if resta is not None and resta < envio.FOLGA_MINIMA_S:   # sem saldo: o item fica como esta, sem gastar tentativa
            resultados.append((int(row["id"]), False, f"[{envio.TEMPO}] prazo do ciclo esgotado; item conservado na fila"))
            break
        try:
            reg = envio.situacao(chave)
        except envio.DiarioIlegivel:
            resultados.append((int(row["id"]), False, f"[{envio.ANTES_ENTER}] diario de envio ilegivel; item conservado na fila, nada enviado"))
            break
        # com disparo registrado (sem desfecho, confirmado ou contestado) o canal so LE: nao ha o que revalidar nem rotular
        so_leitura = bool(reg) and reg.get("estado") in _TEM_DISPARO and envio.mesma_entrega(reg, chave, envio.hash_texto(base))
        if row["tipo"] == "alerta":
            vencido = str(row["expira_em"] or "") < _fmt(agora_dt)
            if vencido and not so_leitura:
                if revalidar is None or row["oferta_id"] is None:
                    ativa, motivo = False, "alerta vencido e sem como revalidar"
                else:
                    try:
                        ativa, motivo = revalidar(int(row["oferta_id"]))
                    except Exception as exc:  # noqa: BLE001 - na duvida, nao entrega promocao velha
                        ativa, motivo = False, f"revalidacao falhou: {str(exc)[:80]}"
                if not ativa:
                    resultados.append((int(row["id"]), False, _descartar_revalidacao(con, row, chave, motivo)))
                    continue
                texto = (f"🔄 *Alerta atrasado, revalidado na fonte as {agora_dt:%H:%M}* "
                         f"(detectado as {hora}). Confira antes de pagar.\n\n{texto}")
        elif not so_leitura:
            texto = f"📬 *Reenvio* (a mensagem das {hora} nao tinha saido na hora)\n\n{texto}"
        _t = time.perf_counter()

        def reconferir(oid=int(row["id"]), tipo=row["tipo"], chave_lida=chave) -> tuple[bool, str] | None:
            if _desligado(tipo, alertas_ligados):
                return envio.resultado(envio.RETIRADO, _DESLIGADOS)
            with _visao_atual(con) as v:
                if not _aberto(v, oid):
                    return envio.resultado(envio.RETIRADO, _SAIU_DA_FILA)
                destino, b = _resolver_chave(v, v.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone())
            if b:
                return b
            return None if destino == chave_lida else envio.resultado(envio.ANTES_ENTER, "identidade do item mudou; nada enviado")

        with envio.conferencia(reconferir):
            if so_leitura:
                with envio.so_leitura():   # o disparo pendente pode ser abortado por outra execucao: ai nada novo sai sem revalidar
                    ok, info = envio.chamar(enviar_fn, texto, chave, conteudo=base)
            else:
                ok, info = envio.chamar(enviar_fn, texto, chave, conteudo=base)
        try:  # medir nunca derruba a entrega
            from . import latencia
            na_fila = (dt.datetime.now() - dt.datetime.strptime(str(row["criado_em"])[:19], "%Y-%m-%d %H:%M:%S")).total_seconds()
            latencia.registrar("envio_fila", outbox_id=int(row["id"]), tipo=row["tipo"], ok=bool(ok),
                               duplicado=(not ok and envio.codigo(info) == envio.DUPLICADO) or None, duracao_s=round(time.perf_counter() - _t, 2),
                               na_fila_s=round(na_fila, 1) if 0 <= na_fila < 7 * 86400 else None)
        except Exception:  # noqa: BLE001
            pass
        if not ok and envio.codigo(info) in (envio.POSSE, envio.SESSAO) and _recuperar_do_diario(con, row, chave):
            ok, info = True, f"[{envio.CONFIRMADO}] ja confirmado no diario (conta conferida; destino nao revalidado: canal indisponivel); nada reenviado"
        else:
            _gravar_resultado(con, row, ok, info)
        resultados.append((int(row["id"]), ok, info))
        if not ok and envio.codigo(info) not in (envio.DUPLICADO, envio.RETIRADO):
            break  # canal instavel: nao insiste com as demais agora
    return resultados


def aplicar_reconciliacao(con: sqlite3.Connection, resultados: list[dict[str, Any]] | None = None) -> list[int]:  # noqa: ARG001
    """Marca como enviados os itens em `incerto_aguarda_reconciliacao` cuja entrega o DIARIO confirma COM prova compativel de
    conta e destino (e nao contestada ao vivo). Nao depende da lista devolvida pela leitura (recupera a queda entre o diario e
    o banco) e casa pela identidade da entrega, nunca so pelo texto. Item antigo repetido: so o dono da prova pode ser
    promovido; as copias sao descartadas. Nada volta a ficar pendente: o que nao tem prova compativel continua bloqueado."""
    marcados: list[int] = []
    conta_h = envio.conta_esperada_h()
    for row in con.execute("SELECT * FROM outbox WHERE desfecho = ? AND enviado_em IS NULL ORDER BY id", (envio.DESFECHO_INCERTO,)).fetchall():
        atual = con.execute("SELECT * FROM outbox WHERE id=?", (row["id"],)).fetchone()
        if atual is None or atual["desfecho"] != envio.DESFECHO_INCERTO:
            continue                     # uma copia descartada nesta mesma volta
        try:
            chave, bloqueio = _resolver_chave(con, atual)
        except envio.DiarioIlegivel:
            continue
        if bloqueio:
            continue
        try:
            reg = envio.situacao(chave)
        except envio.DiarioIlegivel:
            continue
        if envio.confirmada_offline(reg, chave, envio.hash_texto(atual["texto"]), conta_h) \
                and _promover(con, atual["id"], envio.DESFECHO_INCERTO):
            with _transacao(con):
                con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=?", ("[confirmado] reconciliado pela leitura do canal", atual["id"]))
            marcados.append(int(atual["id"]))
    return marcados
