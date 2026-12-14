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
                con.execute("UPDATE outbox SET desfecho = ?, ultimo_erro = ? WHERE id = ?", (desfecho, erro[:300], ant["id"]))
                con.commit()
            return int(ant["id"])
    cur = con.execute(
        "INSERT INTO outbox (criado_em, origem, texto, tentativas, ultimo_erro, tipo, expira_em, oferta_id, desfecho, entrega) "
        "VALUES (?,?,?,1,?,?,?,?,?,?)",
        (_fmt(agora_dt), origem, texto, erro[:300], tipo, _fmt(agora_dt + dt.timedelta(minutes=ttl_min)), oferta_id,
         desfecho, entrega),
    )
    con.commit()
    return int(cur.lastrowid)


def encerrar_vencidas(con: sqlite3.Connection, agora_dt: dt.datetime | None = None) -> int:
    """Relatorio vencido e descartado. Alerta vencido NAO e descartado aqui: depende da revalidacao."""
    agora_dt = agora_dt or dt.datetime.now()
    cur = con.execute(
        "UPDATE outbox SET desfecho='expirado_ttl' WHERE enviado_em IS NULL AND desfecho IS NULL AND tipo='relatorio' AND expira_em < ?",
        (_fmt(agora_dt),),
    )
    # tentativas esgotadas
    cur2 = con.execute(
        "UPDATE outbox SET desfecho='tentativas_esgotadas' WHERE enviado_em IS NULL AND desfecho IS NULL AND tentativas >= ?",
        (MAX_TENTATIVAS,),
    )
    con.commit()
    return cur.rowcount + cur2.rowcount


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
    ou sao desligados: alerta que esperava envio nao pode sair depois do kill switch."""
    cur = con.execute("UPDATE outbox SET desfecho='descartado_alertas_desligados', ultimo_erro=? WHERE tipo='alerta' AND enviado_em IS NULL AND desfecho IS NULL",
                      (motivo[:300],))
    con.commit()
    return cur.rowcount


def contar_pendentes(con: sqlite3.Connection) -> int:
    return len(pendentes(con, limite=1000))


def _chave_do_item(con: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Identidade da entrega do item. Item antigo (sem `entrega`): entre a chave propria e a que a origem teria usado,
    vale primeiro a que tem disparo sem desfecho (bloqueia), depois a que tem qualquer registro."""
    if row["entrega"]:
        return row["entrega"]
    chaves = [f"outbox:{row['id']}"]
    h = envio.hash_texto(row["texto"])
    if row["tipo"] == "alerta":
        if row["oferta_id"] is not None:
            chaves.append(f"alerta:{row['oferta_id']}:{h}")
            chaves += [f"candidato:{r[0]}" for r in con.execute(
                "SELECT id FROM candidatos_alerta WHERE oferta_id = ? AND mensagem = ?", (row["oferta_id"], row["texto"]))]
    else:
        chaves.append(f"relatorio:{row['origem']}:{h}")
    for tem in (envio.pendente, envio.tem_registro):
        for ch in chaves:
            if tem(ch):
                return ch
    return chaves[0]


def _promover(con: sqlite3.Connection, oid: int, de: str | None) -> bool:
    cur = con.execute("UPDATE outbox SET desfecho='enviado', enviado_em=?, ultimo_erro=NULL WHERE id=? AND enviado_em IS NULL AND desfecho IS ?",
                      (agora(), oid, de))
    con.commit()
    return cur.rowcount == 1


def drenar(
    con: sqlite3.Connection,
    enviar_fn: Callable[[str], tuple[bool, str]],
    limite: int = 3,
    *,
    revalidar: Callable[[int], tuple[bool, str]] | None = None,
    agora_dt: dt.datetime | None = None,
) -> list[tuple[int, bool, str]]:
    """Tenta entregar a fila, do mais antigo ao mais novo. `revalidar(oferta_id) -> (ativa, motivo)` e exigido
    para alerta vencido; sem ele (ou com resposta negativa/erro) o alerta vencido e descartado."""
    agora_dt = agora_dt or dt.datetime.now()
    resultados: list[tuple[int, bool, str]] = []
    for row in pendentes(con, limite, agora_dt=agora_dt):
        base = texto = row["texto"]
        hora = str(row["criado_em"])[11:16]
        chave = _chave_do_item(con, row)
        if envio.confirmada(chave, envio.hash_texto(base)):   # caiu entre o canal e o banco: so atualiza a fila
            _promover(con, row["id"], None)
            resultados.append((int(row["id"]), True, f"[{envio.CONFIRMADO}] ja confirmado no diario; nada reenviado"))
            continue
        resta = envio.restante()
        if resta is not None and resta < envio.FOLGA_MINIMA_S:   # sem saldo: o item fica como esta, sem gastar tentativa
            resultados.append((int(row["id"]), False, f"[{envio.TEMPO}] prazo do ciclo esgotado; item conservado na fila"))
            break
        # com disparo sem desfecho o canal so LE: nao ha o que revalidar nem rotular
        so_leitura = envio.pendente(chave, envio.hash_texto(base))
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
                    con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=?",
                                ("descartado_revalidacao", motivo[:300], row["id"]))
                    con.commit()
                    resultados.append((int(row["id"]), False, f"descartado: {motivo}"))
                    continue
                texto = (f"🔄 *Alerta atrasado, revalidado na fonte as {agora_dt:%H:%M}* "
                         f"(detectado as {hora}). Confira antes de pagar.\n\n{texto}")
        elif not so_leitura:
            texto = f"📬 *Reenvio* (a mensagem das {hora} nao tinha saido na hora)\n\n{texto}"
        _t = time.perf_counter()
        ok, info = envio.chamar(enviar_fn, texto, chave, conteudo=base)
        try:  # medir nunca derruba a entrega
            from . import latencia
            na_fila = (dt.datetime.now() - dt.datetime.strptime(str(row["criado_em"])[:19], "%Y-%m-%d %H:%M:%S")).total_seconds()
            latencia.registrar("envio_fila", outbox_id=int(row["id"]), tipo=row["tipo"], ok=bool(ok), duracao_s=round(time.perf_counter() - _t, 2),
                               na_fila_s=round(na_fila, 1) if 0 <= na_fila < 7 * 86400 else None)
        except Exception:  # noqa: BLE001
            pass
        if ok:
            con.execute("UPDATE outbox SET enviado_em = ?, ultimo_erro = NULL, desfecho='enviado' WHERE id = ?", (agora(), row["id"]))
        elif envio.e_incerto(info):
            con.execute("UPDATE outbox SET desfecho = ?, ultimo_erro = ? WHERE id = ?", (envio.DESFECHO_INCERTO, info[:300], row["id"]))
        else:
            con.execute("UPDATE outbox SET tentativas = tentativas + 1, ultimo_erro = ? WHERE id = ?", (info[:300], row["id"]))
        con.commit()
        resultados.append((int(row["id"]), ok, info))
        if not ok:
            break  # canal instavel: nao insiste com as demais agora
    return resultados


def aplicar_reconciliacao(con: sqlite3.Connection, resultados: list[dict[str, Any]] | None = None) -> list[int]:  # noqa: ARG001
    """Marca como enviados os itens em `incerto_aguarda_reconciliacao` cuja entrega o DIARIO confirma. Nao depende da lista
    devolvida pela leitura (recupera a queda entre o diario e o banco) e casa pela identidade da entrega, nunca so pelo
    texto. Nada volta a ficar pendente: o que nao tem prova continua bloqueado."""
    marcados: list[int] = []
    for row in con.execute("SELECT * FROM outbox WHERE desfecho = ? AND enviado_em IS NULL ORDER BY id", (envio.DESFECHO_INCERTO,)).fetchall():
        chave = _chave_do_item(con, row)
        if not row["entrega"] and not chave.startswith("outbox:"):   # antigo: chave derivada tem de apontar para UM item so
            iguais = con.execute("SELECT COUNT(*) FROM outbox WHERE entrega IS NULL AND texto = ?", (row["texto"],)).fetchone()[0]
            if iguais > 1:
                continue
        if envio.confirmada(chave, envio.hash_texto(row["texto"])) and _promover(con, row["id"], envio.DESFECHO_INCERTO):
            con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=?", ("[confirmado] reconciliado pela leitura do canal", row["id"]))
            con.commit()
            marcados.append(int(row["id"]))
    return marcados
