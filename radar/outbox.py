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
"""

from __future__ import annotations

import datetime as dt
import time
import sqlite3
from typing import Any, Callable

from . import envio
from .db import agora

MAX_TENTATIVAS = 6
TTL_RELATORIO_H = 24.0
TTL_ALERTA_MIN = 30.0
# Desfechos que uma confirmacao comprovada ainda pode corrigir para 'enviado' (o retorno chegou depois do encerramento).
_CORRIGIVEIS = (envio.DESFECHO_INCERTO, "expirado_ttl", "tentativas_esgotadas", "descartado_revalidacao",
                "descartado_alertas_desligados", envio.DESFECHO_DUPLICATA)
_TEM_DISPARO = envio.PENDENTE | envio.CONFIRMADOS | {envio.CONTESTADO}


def _fmt(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M:%S")


def enfileirar(
    con: sqlite3.Connection, texto: str, origem: str, erro: str, *, tipo: str = "relatorio",
    ttl_min: float | None = None, oferta_id: int | None = None, agora_dt: dt.datetime | None = None, entrega: str | None = None,
) -> int:
    agora_dt = agora_dt or dt.datetime.now()
    if ttl_min is None:
        ttl_min = TTL_ALERTA_MIN if tipo == "alerta" else TTL_RELATORIO_H * 60
    desfecho = envio.desfecho_na_fila(erro)
    if entrega:   # a mesma entrega nao vira um segundo item (o relatorio repetido nao duplica a fila)
        ant = con.execute("SELECT id, desfecho FROM outbox WHERE entrega = ? AND texto = ? AND (desfecho IS NULL OR desfecho IN (?, 'enviado')) "
                          "ORDER BY id LIMIT 1", (entrega, texto, envio.DESFECHO_INCERTO)).fetchone()
        if ant:
            if desfecho and ant["desfecho"] is None:
                # S02-R4 (A7): so grava se o item continua como foi lido; outra execucao pode ter confirmado no meio
                con.execute("UPDATE outbox SET desfecho = ?, ultimo_erro = ? WHERE id = ? AND enviado_em IS NULL AND desfecho IS NULL",
                            (desfecho, erro[:300], ant["id"]))
                con.commit()
            return int(ant["id"])
    cur = con.execute(
        "INSERT INTO outbox (criado_em, origem, texto, tentativas, ultimo_erro, tipo, expira_em, oferta_id, desfecho, entrega) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_fmt(agora_dt), origem, texto, 0 if envio.sem_saldo(erro) else 1, erro[:300], tipo, _fmt(agora_dt + dt.timedelta(minutes=ttl_min)), oferta_id,
         desfecho, entrega),
    )
    con.commit()
    return int(cur.lastrowid)


def _fechar_com_diario(con: sqlite3.Connection, rows: list[sqlite3.Row], desfecho_final: str, motivo: str | None = None) -> int:
    """Antes de dar um item como vencido, esgotado ou descartado, consulta o diario: confirmacao compativel vira 'enviado'
    (nunca autoriza nova entrega), disparo sem desfecho (ou confirmacao sem prova compativel, ou contestada) vira
    'incerto_aguarda_reconciliacao'; so o que nao tem nenhum disparo registrado recebe o desfecho final. Cada gravacao e
    condicionada ao estado lido."""
    n = 0
    conta_h = envio.conta_esperada_h()
    for row in rows:
        chave = _chave_do_item(con, row)
        ent_h = envio.hash_texto(row["texto"])
        try:
            reg = envio.situacao(chave)
        except envio.DiarioIlegivel:
            reg = {"estado": "incerto"}      # ilegivel: na duvida nao encerra como se nada tivesse saido
        if envio.confirmada_offline(reg, chave, ent_h, conta_h):
            if _promover(con, row["id"], None):
                con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=?", ("[confirmado] recuperado do diario antes de encerrar", row["id"]))
                con.commit()
                n += 1
        elif reg and reg.get("estado") in _TEM_DISPARO:
            cur = con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                              (envio.DESFECHO_INCERTO, "[incerto] ha disparo no diario sem prova compativel; nada reenviado", row["id"]))
            con.commit()
            n += cur.rowcount
        else:
            cur = con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=COALESCE(?, ultimo_erro) WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                              (desfecho_final, motivo and motivo[:300], row["id"]))
            con.commit()
            n += cur.rowcount
    return n


def encerrar_vencidas(con: sqlite3.Connection, agora_dt: dt.datetime | None = None) -> int:
    """Relatorio vencido e descartado. Alerta vencido NAO e descartado aqui: depende da revalidacao. Antes de encerrar por
    validade ou por tentativas esgotadas o diario e consultado (ver `_fechar_com_diario`)."""
    agora_dt = agora_dt or dt.datetime.now()
    # estado contraditorio herdado (enviado_em preenchido com outro desfecho): a entrega ja saiu, vale o enviado
    con.execute("UPDATE outbox SET desfecho='enviado' WHERE enviado_em IS NOT NULL AND desfecho IS NOT 'enviado'")
    con.commit()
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
        try:
            chaves += [f"candidato:{r[0]}" for r in con.execute(
                "SELECT id FROM candidatos_alerta WHERE oferta_id = ? AND mensagem = ? ORDER BY id", (oferta_id, texto))]
        except sqlite3.Error:
            pass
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
    for tem in (envio.pendente, envio.tem_registro):
        for ch in chaves:
            if tem(ch):
                return ch
    return chaves[1] if len(chaves) > 1 else proprias


def _promover(con: sqlite3.Connection, oid: int, de: str | None) -> bool:
    cur = con.execute("UPDATE outbox SET desfecho='enviado', enviado_em=?, ultimo_erro=NULL WHERE id=? AND enviado_em IS NULL AND desfecho IS ?",
                      (agora(), oid, de))
    con.commit()
    return cur.rowcount == 1


def _grupo_legado(con: sqlite3.Connection, texto: str, tipo: str, origem: str, oferta_id: int | None) -> list[sqlite3.Row]:
    return con.execute(f"SELECT * FROM outbox WHERE entrega IS NULL AND {_mesmo_conteudo(tipo)} ORDER BY id",
                       _params(tipo, texto, origem, oferta_id)).fetchall()


def _adotados(con: sqlite3.Connection, texto: str, tipo: str, origem: str | None, oferta_id: int | None, chaves) -> list[sqlite3.Row]:
    """Itens do mesmo conteudo que ja tem identidade equivalente e ainda contam (pendente, incerto ou enviado)."""
    chaves = sorted(set(chaves))
    if not chaves:
        return []
    marcas = ",".join("?" * len(chaves))
    return con.execute(f"SELECT * FROM outbox WHERE entrega IN ({marcas}) AND {_mesmo_conteudo(tipo)} "
                       "AND (desfecho IS NULL OR desfecho IN (?, 'enviado')) ORDER BY id",
                       (*chaves, *_params(tipo, texto, origem, oferta_id), envio.DESFECHO_INCERTO)).fetchall()


def _prova_do_item(row: sqlite3.Row) -> str | None:
    """O que o proprio item antigo diz: 'confirmado', 'pendente' ou None."""
    if row["enviado_em"] is not None or row["desfecho"] == "enviado":
        return "confirmado"
    if row["desfecho"] == envio.DESFECHO_INCERTO:
        return "pendente"
    return None


def _tem_prova_propria(row: sqlite3.Row) -> bool:
    """O item antigo tem prova SUA: registro do diario com a chave da fila da S02-R1 (`outbox:<id>`) ou envio confirmado."""
    return _prova_do_item(row) == "confirmado" or envio.tem_registro(f"outbox:{row['id']}")


def _descartar_copia(con: sqlite3.Connection, oid: int, motivo: str) -> None:
    con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND (desfecho IS NULL OR desfecho = ?)",
                (envio.DESFECHO_DUPLICATA, f"[{envio.DUPLICADO}] {motivo}"[:300], oid, envio.DESFECHO_INCERTO))
    con.commit()


def _bloquear(con: sqlite3.Connection, oid: int, motivo: str) -> None:
    con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                (envio.DESFECHO_INCERTO, f"[{envio.INCERTO}] {motivo}"[:300], oid))
    con.commit()


def _herdar_prova(row: sqlite3.Row, entrega: str, ent_h: str, texto: str) -> None:  # noqa: ARG001
    prova = _prova_do_item(row)
    try:
        if envio.herdar(entrega, f"outbox:{row['id']}", ent_h):
            return
        if envio.tem_registro(entrega):
            return
        if prova == "confirmado":
            envio.marcar(entrega, "confirmado", via="fila_antiga", ent_h=ent_h, hash_texto=ent_h)
        elif prova == "pendente":
            envio.marcar(entrega, "incerto", via="fila_antiga", ent_h=ent_h, hash_texto=ent_h, motivo="item antigo da fila sem referencia da mensagem")
    except (envio.DiarioIlegivel, OSError):
        pass


def _unificar_equivalentes(con: sqlite3.Connection, chave: str, texto: str, tipo: str, origem: str | None,
                           oferta_id: int | None) -> None:
    """Itens ja adotados por OUTRA chave equivalente (ex.: `alerta:` contra `candidato:`) sao a mesma entrega que `chave`: a
    prova deles passa para `chave` antes de qualquer disparo; item sem disparo nenhum passa a usar `chave` (S02-R4, A3)."""
    ent_h = envio.hash_texto(texto)
    outras = [c for c in _equivalentes(con, tipo, texto, origem, oferta_id) if c != chave]
    for r in _adotados(con, texto, tipo, origem, oferta_id, outras):
        k2 = r["entrega"]
        try:
            s2 = envio.situacao(k2)
        except envio.DiarioIlegivel:
            continue                      # o canal recusa disparar com o diario ilegivel
        if s2 and s2.get("estado") in _TEM_DISPARO:
            envio.herdar(chave, k2, ent_h)
        elif _prova_do_item(r):
            _herdar_prova(r, chave, ent_h, texto)
        else:
            con.execute("UPDATE outbox SET entrega=? WHERE id=? AND entrega=? AND enviado_em IS NULL AND desfecho IS NULL", (chave, r["id"], k2))
            con.commit()


def _adotar_grupo(con: sqlite3.Connection, grupo: list[sqlite3.Row], chave: str, texto: str,
                  ja_tem_dono: bool) -> tuple[sqlite3.Row | None, tuple[bool, str] | None]:
    """Itens antigos iguais (sem identidade). Decisao do Josemar (S02-R4): a prova e de UM item so. Quem tem prova propria (ou,
    sem prova, o mais antigo) adota a identidade e herda a prova; as copias saem como `descartado_duplicata`, nunca como
    enviadas. Mais de um item com prova propria: identidade ambigua, os que tem prova ficam incertos. `ja_tem_dono`: outro
    item ja responde por esta entrega, entao todo o grupo e copia. Devolve (dono, bloqueio)."""
    if not grupo:
        return None, None
    com_prova = [r for r in grupo if _tem_prova_propria(r)]
    if ja_tem_dono or len(com_prova) > 1:
        for r in grupo:
            if r in com_prova and len(com_prova) > 1:
                _bloquear(con, r["id"], "itens antigos repetidos com mais de uma prova; identidade ambigua, nada reenviado")
            elif r in com_prova:
                _herdar_prova(r, chave, envio.hash_texto(texto), texto)
                _descartar_copia(con, r["id"], "copia de item antigo; a entrega ja pertence a outro item da fila")
            else:
                _descartar_copia(con, r["id"], "copia de item antigo; a entrega ja pertence a outro item da fila")
        if len(com_prova) > 1:
            return None, envio.resultado(envio.INCERTO, "itens antigos repetidos com mais de uma prova; identidade ambigua, nada reenviado")
        return None, None
    dono = com_prova[0] if com_prova else next((r for r in grupo if _prova_do_item(r)), grupo[0])
    for r in grupo:
        if r["id"] != dono["id"]:
            _descartar_copia(con, r["id"], "copia de item antigo repetido; a entrega segue pelo item com a prova (ou o mais antigo)")
    con.execute("UPDATE outbox SET entrega=? WHERE id=? AND entrega IS NULL", (chave, dono["id"]))
    con.commit()
    _herdar_prova(dono, chave, envio.hash_texto(texto), texto)
    return dono, None


def adotar_legado(con: sqlite3.Connection | None, *, texto: str, origem: str, tipo: str, entrega: str, oferta_id: int | None = None) -> tuple[bool, str] | None:
    """A origem vai entregar `entrega`. Antes de qualquer disparo: (1) item da fila ja adotado por chave equivalente passa a
    prova para `entrega` (ou passa a usar `entrega`, se nada saiu); (2) item antigo da fila (sem identidade) com o mesmo
    conteudo adota `entrega` e herda a prova, e as copias sao descartadas. Devolve None se a origem pode seguir (o diario
    decide) ou (False, [incerto]) quando a identidade e ambigua."""
    if con is None:
        return None
    try:
        _unificar_equivalentes(con, entrega, texto, tipo, origem, oferta_id)
        grupo = _grupo_legado(con, texto, tipo, origem, oferta_id)
        if not grupo:
            return None
        dono = bool(_adotados(con, texto, tipo, origem, oferta_id, _equivalentes(con, tipo, texto, origem, oferta_id) + [entrega]))
        return _adotar_grupo(con, grupo, entrega, texto, dono)[1]
    except sqlite3.Error:
        return None


def _resolver_chave(con: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, tuple[bool, str] | None]:
    """Chave da entrega do item para a drenagem e a reconciliacao. Item com identidade: unifica as chaves equivalentes. Item
    antigo: adota a identidade da origem (a que ja tem registro, ou a primeira) e herda a prova; copia de item antigo, ou
    item cuja entrega ja pertence a outro, e descartada sem disparo."""
    if row["entrega"]:
        _unificar_equivalentes(con, row["entrega"], row["texto"], row["tipo"], row["origem"], row["oferta_id"])
        return row["entrega"], None
    chaves = _chaves_de_origem(con, row)
    destino = next((c for c in chaves if envio.tem_registro(c)), chaves[0] if chaves else f"outbox:{row['id']}")
    if chaves:
        _unificar_equivalentes(con, destino, row["texto"], row["tipo"], row["origem"], row["oferta_id"])
    grupo = _grupo_legado(con, row["texto"], row["tipo"], row["origem"], row["oferta_id"])
    ja_tem_dono = bool(_adotados(con, row["texto"], row["tipo"], row["origem"], row["oferta_id"], chaves + [destino]))
    dono, bloqueio = _adotar_grupo(con, grupo, destino, row["texto"], ja_tem_dono)
    if bloqueio:
        return destino, bloqueio
    if dono is None or dono["id"] != row["id"]:
        return destino, envio.resultado(envio.DUPLICADO, "copia de item antigo descartada; a entrega pertence a outro item, nada enviado")
    return destino, None


def _gravar_resultado(con: sqlite3.Connection, row: sqlite3.Row, ok: bool, info: str) -> None:
    """Grava o desfecho da entrega SO se o item continua como foi lido: retorno atrasado nunca substitui uma confirmacao mais
    recente nem deixa `enviado_em` com desfecho contraditorio. Confirmacao comprovada corrige um encerramento feito no meio
    (descarte por revalidacao, alertas desligados, validade)."""
    oid = row["id"]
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
    elif envio.sem_saldo(info):
        con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL", (info[:300], oid))
    else:
        con.execute("UPDATE outbox SET tentativas = tentativas + 1, ultimo_erro = ? WHERE id = ? AND enviado_em IS NULL AND desfecho IS NULL",
                    (info[:300], oid))
    con.commit()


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


def drenar(
    con: sqlite3.Connection,
    enviar_fn: Callable[[str], tuple[bool, str]],
    limite: int = 3,
    *,
    revalidar: Callable[[int], tuple[bool, str]] | None = None,
    agora_dt: dt.datetime | None = None,
) -> list[tuple[int, bool, str]]:
    """Tenta entregar a fila, do mais antigo ao mais novo. `revalidar(oferta_id) -> (ativa, motivo)` e exigido
    para alerta vencido; sem ele (ou com resposta negativa/erro) o alerta vencido e descartado. S02-R4 (A4): antes da
    revalidacao o diario e consultado; entrega ja disparada (confirmada, sem desfecho ou contestada) so e LIDA, nunca
    descartada nem revalidada, e diario ilegivel conserva o item."""
    agora_dt = agora_dt or dt.datetime.now()
    resultados: list[tuple[int, bool, str]] = []
    for row in pendentes(con, limite, agora_dt=agora_dt):
        base = texto = row["texto"]
        hora = str(row["criado_em"])[11:16]
        chave, bloqueio = _resolver_chave(con, row)
        if bloqueio:
            resultados.append((int(row["id"]), False, bloqueio[1]))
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
                    con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                                ("descartado_revalidacao", motivo[:300], row["id"]))
                    con.commit()
                    resultados.append((int(row["id"]), False, f"descartado: {motivo}"))
                    continue
                texto = (f"🔄 *Alerta atrasado, revalidado na fonte as {agora_dt:%H:%M}* "
                         f"(detectado as {hora}). Confira antes de pagar.\n\n{texto}")
        elif not so_leitura:
            texto = f"📬 *Reenvio* (a mensagem das {hora} nao tinha saido na hora)\n\n{texto}"
        _t = time.perf_counter()
        if so_leitura:
            with envio.so_leitura():   # o disparo pendente pode ser abortado por outra execucao: ai nada novo sai sem revalidar
                ok, info = envio.chamar(enviar_fn, texto, chave, conteudo=base)
        else:
            ok, info = envio.chamar(enviar_fn, texto, chave, conteudo=base)
        try:  # medir nunca derruba a entrega
            from . import latencia
            na_fila = (dt.datetime.now() - dt.datetime.strptime(str(row["criado_em"])[:19], "%Y-%m-%d %H:%M:%S")).total_seconds()
            latencia.registrar("envio_fila", outbox_id=int(row["id"]), tipo=row["tipo"], ok=bool(ok), duracao_s=round(time.perf_counter() - _t, 2),
                               na_fila_s=round(na_fila, 1) if 0 <= na_fila < 7 * 86400 else None)
        except Exception:  # noqa: BLE001
            pass
        if not ok and envio.codigo(info) in (envio.POSSE, envio.SESSAO) and _recuperar_do_diario(con, row, chave):
            ok, info = True, f"[{envio.CONFIRMADO}] ja confirmado no diario (conta conferida; destino nao revalidado: canal indisponivel); nada reenviado"
        else:
            _gravar_resultado(con, row, ok, info)
        resultados.append((int(row["id"]), ok, info))
        if not ok and envio.codigo(info) != envio.DUPLICADO:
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
            con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=?", ("[confirmado] reconciliado pela leitura do canal", atual["id"]))
            con.commit()
            marcados.append(int(atual["id"]))
    return marcados
