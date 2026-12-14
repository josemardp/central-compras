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
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_fmt(agora_dt), origem, texto, 0 if envio.sem_saldo(erro) else 1, erro[:300], tipo, _fmt(agora_dt + dt.timedelta(minutes=ttl_min)), oferta_id,
         desfecho, entrega),
    )
    con.commit()
    return int(cur.lastrowid)


def _fechar_com_diario(con: sqlite3.Connection, rows: list[sqlite3.Row], desfecho_final: str, motivo: str | None = None) -> int:
    """Antes de dar um item como vencido, esgotado ou descartado, consulta o diario: confirmacao compativel vira 'enviado'
    (nunca autoriza nova entrega), disparo sem desfecho vira 'incerto_aguarda_reconciliacao'; so o que nao tem nenhum disparo
    registrado recebe o desfecho final. Cada gravacao e condicionada ao estado lido."""
    n = 0
    conta_h = envio.conta_esperada_h()
    for row in rows:
        chave = _chave_do_item(con, row)
        ent_h = envio.hash_texto(row["texto"])
        try:
            reg = envio.situacao(chave)
        except envio.DiarioIlegivel:
            reg = {"estado": "incerto"}      # ilegivel: na duvida nao encerra como se nada tivesse saido
        if reg and reg.get("estado") in envio.CONFIRMADOS and envio.mesma_entrega(reg, chave, ent_h) and envio.prova_compativel(reg, conta_h):
            if _promover(con, row["id"], None):
                con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=?", ("[confirmado] recuperado do diario antes de encerrar", row["id"]))
                con.commit()
                n += 1
        elif reg and reg.get("estado") in (envio.PENDENTE | envio.CONFIRMADOS):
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


def _chaves_de_origem(con: sqlite3.Connection, row: sqlite3.Row) -> list[str]:
    """Chaves que a ORIGEM pode ter usado para este item (so itens antigos, sem `entrega`)."""
    h = envio.hash_texto(row["texto"])
    if row["tipo"] == "alerta":
        chaves = []
        if row["oferta_id"] is not None:
            chaves.append(f"alerta:{row['oferta_id']}:{h}")
            try:
                chaves += [f"candidato:{r[0]}" for r in con.execute(
                    "SELECT id FROM candidatos_alerta WHERE oferta_id = ? AND mensagem = ? ORDER BY id", (row["oferta_id"], row["texto"]))]
            except sqlite3.Error:
                pass
        return chaves
    return [f"relatorio:{row['origem']}:{h}"]


def _chave_do_item(con: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Identidade da entrega do item. Item antigo (sem `entrega`): entre a chave propria e as que a origem teria usado, vale
    primeiro a que tem disparo sem desfecho (bloqueia), depois a que tem qualquer registro; sem registro, a da origem."""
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
    if tipo == "alerta":
        return con.execute("SELECT * FROM outbox WHERE entrega IS NULL AND tipo='alerta' AND texto=? AND oferta_id IS ? ORDER BY id",
                           (texto, oferta_id)).fetchall()
    return con.execute("SELECT * FROM outbox WHERE entrega IS NULL AND tipo!='alerta' AND texto=? AND origem=? ORDER BY id",
                       (texto, origem)).fetchall()


def _prova_do_item(row: sqlite3.Row) -> str | None:
    """O que o proprio item antigo diz: 'confirmado', 'pendente' ou None."""
    if row["enviado_em"] is not None or row["desfecho"] == "enviado":
        return "confirmado"
    if row["desfecho"] == envio.DESFECHO_INCERTO:
        return "pendente"
    return None


def adotar_legado(con: sqlite3.Connection | None, *, texto: str, origem: str, tipo: str, entrega: str, oferta_id: int | None = None) -> tuple[bool, str] | None:
    """A origem vai entregar `entrega`. Item antigo da fila (sem identidade) com o mesmo conteudo e a mesma entrega: adota a
    identidade da origem e herda a prova que o item e o diario ja tem (confirmada ou sem desfecho), ANTES de qualquer disparo.
    Devolve None se a origem pode seguir (o diario ja diz o que fazer) ou um resultado (False, [incerto]) quando a identidade
    e ambigua (dois itens antigos iguais com prova): bloqueado, nada e disparado."""
    if con is None:
        return None
    try:
        grupo = _grupo_legado(con, texto, tipo, origem, oferta_id)
    except sqlite3.Error:
        return None
    if not grupo:
        return None
    ent_h = envio.hash_texto(texto)
    com_prova = [r for r in grupo if _prova_do_item(r) or envio.tem_registro(f"outbox:{r['id']}")]
    try:
        canon_tem = envio.tem_registro(entrega)
    except envio.DiarioIlegivel:
        canon_tem = True
    if len(grupo) > 1 and (com_prova or canon_tem):
        for r in grupo:
            con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                        (envio.DESFECHO_INCERTO, "[incerto] item antigo repetido com prova unica; identidade ambigua, nada reenviado", r["id"]))
        con.commit()
        return envio.resultado(envio.INCERTO, "item antigo repetido na fila com uma unica prova; identidade ambigua, nada reenviado")
    for r in grupo[:1]:
        con.execute("UPDATE outbox SET entrega=? WHERE id=? AND entrega IS NULL", (entrega, r["id"]))
        con.commit()
        _herdar_prova(r, entrega, ent_h, texto)
    return None


def _herdar_prova(row: sqlite3.Row, entrega: str, ent_h: str, texto: str) -> None:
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


def _resolver_chave(con: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, tuple[bool, str] | None]:
    """Chave da entrega do item para a drenagem. Item antigo e adotado: ganha a identidade da origem e herda a prova. Dois
    itens antigos iguais: o mais antigo segue (com a chave da origem), os demais ficam incertos, nunca disparam; com prova
    unica todos ficam bloqueados."""
    if row["entrega"]:
        return row["entrega"], None
    chaves = _chaves_de_origem(con, row)
    ent_h = envio.hash_texto(row["texto"])
    destino = next((c for c in chaves if envio.tem_registro(c)), chaves[0] if chaves else f"outbox:{row['id']}")
    grupo = _grupo_legado(con, row["texto"], row["tipo"], row["origem"], row["oferta_id"])
    proprio = [f"outbox:{r['id']}" for r in grupo]
    com_prova = [r for r in grupo if _prova_do_item(r) or envio.tem_registro(f"outbox:{r['id']}")]
    if len(grupo) > 1:
        if com_prova or envio.tem_registro(destino):
            for r in grupo:
                con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                            (envio.DESFECHO_INCERTO, "[incerto] item antigo repetido com prova unica; identidade ambigua, nada reenviado", r["id"]))
            con.commit()
            return destino, envio.resultado(envio.INCERTO, "item antigo repetido na fila com uma unica prova; identidade ambigua, nada reenviado")
        if row["id"] != grupo[0]["id"]:
            con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                        (envio.DESFECHO_INCERTO, "[incerto] repeticao de item antigo ja entregue por outro item igual; nada reenviado", row["id"]))
            con.commit()
            return destino, envio.resultado(envio.INCERTO, "item antigo repetido; entregue pelo item mais antigo, nada reenviado")
    irmao = con.execute("SELECT id FROM outbox WHERE entrega = ? AND texto = ? AND id <> ? LIMIT 1", (destino, row["texto"], row["id"])).fetchone()
    if irmao:     # outro item igual ja assumiu esta entrega: esta copia nunca dispara nem herda a mesma prova
        con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                    (envio.DESFECHO_INCERTO, "[incerto] repeticao de item antigo ja entregue por outro item igual; nada reenviado", row["id"]))
        con.commit()
        return destino, envio.resultado(envio.INCERTO, "item antigo repetido; a entrega pertence ao item mais antigo, nada reenviado")
    con.execute("UPDATE outbox SET entrega=? WHERE id=? AND entrega IS NULL", (destino, row["id"]))
    con.commit()
    _herdar_prova(row, destino, ent_h, row["texto"])
    del proprio
    return destino, None


def _gravar_resultado(con: sqlite3.Connection, row: sqlite3.Row, ok: bool, info: str) -> None:
    """Grava o desfecho da entrega SO se o item continua como foi lido: retorno atrasado nunca substitui uma confirmacao mais
    recente nem deixa `enviado_em` com desfecho contraditorio."""
    oid = row["id"]
    if ok:
        con.execute("UPDATE outbox SET enviado_em=?, ultimo_erro=NULL, desfecho='enviado' WHERE id=? AND enviado_em IS NULL "
                    "AND (desfecho IS NULL OR desfecho IN (?, 'expirado_ttl', 'tentativas_esgotadas'))", (agora(), oid, envio.DESFECHO_INCERTO))
    elif envio.e_incerto(info):
        con.execute("UPDATE outbox SET desfecho=?, ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL",
                    (envio.DESFECHO_INCERTO, info[:300], oid))
    elif envio.sem_saldo(info):
        con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=? AND enviado_em IS NULL AND desfecho IS NULL", (info[:300], oid))
    else:
        con.execute("UPDATE outbox SET tentativas = tentativas + 1, ultimo_erro = ? WHERE id = ? AND enviado_em IS NULL AND desfecho IS NULL",
                    (info[:300], oid))
    con.commit()


def _recuperar_do_diario(con: sqlite3.Connection, row: sqlite3.Row, chave: str) -> bool:
    """Canal indisponivel (aba ocupada, sessao fora): a fila ainda pode registrar a entrega que o diario ja confirmou, desde que a
    conta bata com a configuracao e o destino esteja registrado. So atualiza a fila; nunca dispara."""
    try:
        reg = envio.situacao(chave)
    except envio.DiarioIlegivel:
        return False
    if reg and reg.get("estado") in envio.CONFIRMADOS and envio.mesma_entrega(reg, chave, envio.hash_texto(row["texto"])) \
            and envio.prova_compativel(reg, envio.conta_esperada_h()):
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
    para alerta vencido; sem ele (ou com resposta negativa/erro) o alerta vencido e descartado."""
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
        if not ok:
            break  # canal instavel: nao insiste com as demais agora
    return resultados


def aplicar_reconciliacao(con: sqlite3.Connection, resultados: list[dict[str, Any]] | None = None) -> list[int]:  # noqa: ARG001
    """Marca como enviados os itens em `incerto_aguarda_reconciliacao` cuja entrega o DIARIO confirma COM prova compativel de
    conta e destino. Nao depende da lista devolvida pela leitura (recupera a queda entre o diario e o banco) e casa pela
    identidade da entrega, nunca so pelo texto. Item antigo repetido (identidade ambigua) nunca e promovido. Nada volta a
    ficar pendente: o que nao tem prova compativel continua bloqueado."""
    marcados: list[int] = []
    conta_h = envio.conta_esperada_h()
    for row in con.execute("SELECT * FROM outbox WHERE desfecho = ? AND enviado_em IS NULL ORDER BY id", (envio.DESFECHO_INCERTO,)).fetchall():
        if not row["entrega"] and len(_grupo_legado(con, row["texto"], row["tipo"], row["origem"], row["oferta_id"])) > 1:
            continue
        chave = _chave_do_item(con, row)
        try:
            reg = envio.situacao(chave)
        except envio.DiarioIlegivel:
            continue
        ent_h = envio.hash_texto(row["texto"])
        if reg and reg.get("estado") in envio.CONFIRMADOS and envio.mesma_entrega(reg, chave, ent_h) and envio.prova_compativel(reg, conta_h) \
                and _promover(con, row["id"], envio.DESFECHO_INCERTO):
            con.execute("UPDATE outbox SET ultimo_erro=? WHERE id=?", ("[confirmado] reconciliado pela leitura do canal", row["id"]))
            con.commit()
            marcados.append(int(row["id"]))
    return marcados
