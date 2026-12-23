"""Contrato do envio ao WhatsApp (S02, entrega segura; S02-R1, correcoes da revisao).

O canal continua devolvendo a tupla `(ok, info)` que todos os consumidores ja usam, mas `info` comeca com um codigo:

    [confirmado]          a mensagem com o id desta tentativa esta no chat proprio, aceita pelo servico (ok=True)
    [sessao_indisponivel] aba, navegador, wa-js ou login fora; nada foi enviado
    [tempo_esgotado]      algo antes do envio passou do tempo (ou o prazo do ciclo acabou); nada foi enviado
    [destino_ausente]     conta esperada nao configurada ou chat proprio nao achado
    [destino_ambiguo]     conta logada diferente da esperada, ou destino fora da identidade da conta
    [falha_antes_envio]   recusa comprovadamente anterior ao disparo (diario ilegivel, id invalido etc.)
    [posse_ocupada]       trava de envio ou posse da aba indisponivel (ocupada, auxiliar ausente, sem resposta)
    [item_retirado]       a entrega saiu da fila (ou os alertas foram desligados) antes do disparo; nao volta a fila
    [incerto]             o disparo pode ter acontecido sem confirmacao: NUNCA repetir automaticamente

`ok=True` so com `[confirmado]`. Resultado incoerente (ex.: `(True, "[incerto] ...")`) vira `[incerto]` em `chamar`.

Diario, na pasta privada do radar, com duas testemunhas independentes:
- `envios.jsonl`: registros anexados com fsync. `tentativa` e gravado ANTES do disparo, com o sufixo aleatorio do id da
  mensagem, o hash do destino e o hash do texto. Depois vem `confirmado`, `incerto` ou `abortado` (recusa comprovada antes
  do disparo). Nunca texto, telefone, lid ou nome.
- `envios-pendentes.json`: as chaves ainda sem desfecho comprovado, regravado de forma atomica.
Uma chave pendente em QUALQUER das duas bloqueia novo disparo; so a leitura do canal (mensagem com o mesmo id, no mesmo
destino, com o mesmo texto e aceita) a resolve. Nao ha janela de tempo: incerto continua incerto depois de 72 h. A
compactacao preserva todas as pendencias. Linha corrompida no meio do diario ou arquivo ilegivel bloqueia o envio.

S02-R2, entrega x tentativa:
- a CHAVE e a identidade da entrega, a mesma da origem ate a fila (`relatorio:...`, `candidato:<id>`, `alerta:...`);
- `ent_h` e o hash do conteudo sem os prefixos de reenvio e de revalidacao, que mudam com o horario;
- cada tentativa tem o seu id de mensagem (`msg`); `chamada` marca os registros de UMA chamada (nada e herdado pelo relogio);
- `conta_h` vincula a conta autorizada. Confirmacao de outra conta nao vale como sucesso nem libera reenvio.

S02-R3, tres testemunhas independentes do mesmo registro (`marcar` grava nas tres):
- `envios.jsonl` (diario), `envios-pendentes.json` (so pendencias) e `envios.db` (SQLite com synchronous=FULL, a testemunha
  durável: perder ou truncar o diario nao libera repeticao nem esquece uma confirmacao). Pendente em QUALQUER uma bloqueia;
  confirmado em qualquer uma vale como confirmado. Divergencia entre as referencias de uma mesma tentativa pendente
  (`conflito`) bloqueia e nunca e resolvida por leitura do canal: fica para revisao.
- Limite: se as tres sumirem juntas (pasta apagada), nada local prova o passado. S02-R4: por decisao do Josemar, o canal le o
  chat proprio antes de cada disparo novo e nao repete conteudo que ja esta la (ver `hashes_de_corpo`).
- A linha final interrompida (queda no meio da gravacao) e reparada antes da proxima gravacao: nunca precedeu um disparo.
- A prova de confirmacao carrega conta (`conta_h`) e destino (`alvo_h`). Registro sem conta serve de prova so quando a
  leitura do canal, naquele momento, acha a mensagem no chat da conta logada.

S02-R4:
- `contestado`: o canal, AO VIVO, achou a confirmacao antiga incompativel com o destino atual (ex.: so o lid mudou). Fica
  registrado com a conta vista (`visto_conta_h`); nenhuma rota offline promove a entrega enquanto a conta configurada for
  essa. Uma leitura ao vivo compativel (lid de volta) devolve a `confirmado`.
- `[duplicado]`: o conteudo desta entrega ja esta no chat proprio por outra entrega, ou o item e copia de um item antigo da
  fila. Nada e enviado e o item sai da fila como `descartado_duplicata` (decisao do Josemar: perder o aviso repetido).
- As tres testemunhas sao lidas juntas em toda consulta (`_todos_registros`), inclusive conflito herdado.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import functools
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable

from . import caminhos

CONFIRMADO = "confirmado"
SESSAO = "sessao_indisponivel"
TEMPO = "tempo_esgotado"
DESTINO_AUSENTE = "destino_ausente"
DESTINO_AMBIGUO = "destino_ambiguo"
ANTES_ENTER = "falha_antes_envio"
POSSE = "posse_ocupada"
INCERTO = "incerto"
DUPLICADO = "duplicado"
RETIRADO = "item_retirado"
CODIGOS = (CONFIRMADO, SESSAO, TEMPO, DESTINO_AUSENTE, DESTINO_AMBIGUO, ANTES_ENTER, POSSE, INCERTO, DUPLICADO, RETIRADO)
# Comprovadamente antes do disparo: nada saiu (DUPLICADO tambem nao dispara, mas nao deve ser repetido).
ANTES_DO_ENTER = frozenset({SESSAO, TEMPO, DESTINO_AUSENTE, DESTINO_AMBIGUO, ANTES_ENTER, POSSE, DUPLICADO, RETIRADO})

DESFECHO_INCERTO = "incerto_aguarda_reconciliacao"
DESFECHO_DUPLICATA = "descartado_duplicata"
CONTESTADO = "contestado"
# Leitura do chat antes de disparar (S02-R4): ate quantas mensagens e de quanto tempo para tras.
LEITURA_PREVIA_N = 50
LEITURA_PREVIA_S = 48 * 3600
PREFIXOS_REENVIO = ("\U0001f4ec *Reenvio*", "\U0001f504 *Alerta atrasado")
ARQ_DIARIO = "envios.jsonl"
ARQ_PENDENTES = "envios-pendentes.json"
ARQ_SOMBRA = "envios.db"
# Estados do diario. 'enter' e o registro da S02 (antes do Enter), tratado como tentativa sem referencia de mensagem.
PENDENTE = frozenset({"tentativa", "enter", "incerto"})
CONFIRMADOS = frozenset({"confirmado", "reconciliado"})
RESOLVIDO = CONFIRMADOS | {"abortado", CONTESTADO}
REF_CAMPOS = ("msg", "alvo_h", "hash_texto", "ent_h", "conta_h")
ORIGEM_CAMPOS = ("herdado_de", "item_fila", "origem_prova")
FOLGA_MINIMA_S = 5.0   # com menos prazo que isso nada comeca (nada e disparado)
_MAX_BYTES = 512_000
_GUARDA_RESOLVIDOS_D = 30
_RE_COD = re.compile(r"^\[(\w+)\]")


class DiarioIlegivel(Exception):
    """O diario nao pode ser lido com seguranca: nenhum disparo ate conferir."""


class EstadoOcupado(OSError):
    """Outro processo ou thread segura a exclusao do estado de envio alem da espera."""


_TRAVAS_IN_PROC_GUARD = threading.Lock()
_TRAVAS_IN_PROC: dict[str, list[Any]] = {}


def _trava_thread(chave_arq: str) -> list[Any]:
    with _TRAVAS_IN_PROC_GUARD:
        entrada = _TRAVAS_IN_PROC.get(chave_arq)
        if entrada is None:
            entrada = [threading.RLock(), 0]
            _TRAVAS_IN_PROC[chave_arq] = entrada
        return entrada


def _adquirir_arq_lock(f) -> bool:
    if os.name == "nt":
        import msvcrt

        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            f.write(b"\0")
            f.flush()
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _soltar_arq_lock(f) -> None:
    if os.name == "nt":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def exclusao_estado(espera_s: float | None = 15.0):
    """Exclusao reentrante (thread + processo) sobre o estado local do envio (diario + SQLite outbox).
    Ordem de travas: trava externa 'whatsapp-envio' -> exclusao_estado -> transacao SQLite. Nunca envolve IO de rede/WPP."""
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    arq = d / "estado-envio.lock"
    chave_arq = str(arq.resolve())
    entrada = _trava_thread(chave_arq)
    rlock = entrada[0]
    prazo = None if espera_s is None else time.monotonic() + max(0.0, float(espera_s))
    if not rlock.acquire(timeout=-1 if espera_s is None else max(0.0, float(espera_s))):
        raise EstadoOcupado("estado de envio ocupado por outra thread")
    entrada[1] += 1
    fh = None
    locked = False
    try:
        if entrada[1] == 1:
            fh = open(str(arq), "a+b")
            while not _adquirir_arq_lock(fh):
                if prazo is not None and time.monotonic() >= prazo:
                    raise EstadoOcupado("estado de envio ocupado por outro processo")
                time.sleep(0.02)
            locked = True
        yield
    finally:
        try:
            if fh is not None:
                if locked:
                    try:
                        _soltar_arq_lock(fh)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass
        finally:
            entrada[1] -= 1
            rlock.release()


def _sob_exclusao(fn):
    """Leitura do estado sob a mesma exclusao da gravacao (S02-R8): no Windows um leitor com o arquivo aberto derruba o
    `os.replace` de quem grava. Estado ocupado alem da espera vale como diario ilegivel (bloqueia)."""
    @functools.wraps(fn)
    def com_trava(*args, **kwargs):
        try:
            with exclusao_estado():
                return fn(*args, **kwargs)
        except EstadoOcupado as exc:
            raise DiarioIlegivel("estado de envio ocupado") from exc

    return com_trava


def resultado(codigo: str, motivo: str) -> tuple[bool, str]:
    assert codigo in CODIGOS, codigo
    return codigo == CONFIRMADO, f"[{codigo}] {motivo}"


def codigo(info: Any) -> str | None:
    m = _RE_COD.match(str(info or ""))
    return m.group(1) if m and m.group(1) in CODIGOS else None


def e_incerto(info: Any) -> bool:
    return codigo(info) == INCERTO


def normalizar(texto: str) -> str:
    """Assinatura tolerante: sem marcas de negrito e com espacos e quebras colapsados."""
    return re.sub(r"\s+", " ", str(texto).replace("*", "")).strip()


def hash_texto(texto: str) -> str:
    return hashlib.sha256(normalizar(texto).encode("utf-8")).hexdigest()[:24]


def hash_id(valor: str) -> str:
    """Vincula destino sem guardar o id (telefone ou lid) no diario."""
    return hashlib.sha256(("destino:" + str(valor)).encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------ chave da tentativa
_CHAVE: contextvars.ContextVar[str | None] = contextvars.ContextVar("chave_envio", default=None)
_CONTEUDO: contextvars.ContextVar[str | None] = contextvars.ContextVar("conteudo_envio", default=None)
_CHAMADA: contextvars.ContextVar[str | None] = contextvars.ContextVar("chamada_envio", default=None)


@contextmanager
def chave(valor: str, conteudo: str | None = None):
    """Define a entrega das tentativas feitas dentro do bloco (ex.: 'candidato:12'). `conteudo` e o texto base da entrega,
    sem prefixos que mudam com o horario; sem ele vale o texto enviado. A mesma entrega nunca dispara duas vezes."""
    token = _CHAVE.set(valor)
    token_c = _CONTEUDO.set(None if conteudo is None else hash_texto(conteudo))
    try:
        yield valor
    finally:
        _CONTEUDO.reset(token_c)
        _CHAVE.reset(token)


def chave_atual(texto: str) -> str:
    return _CHAVE.get() or f"texto:{hash_texto(texto)}"


def entrega_h(texto: str) -> str:
    return _CONTEUDO.get() or hash_texto(texto)


@contextmanager
def chamada():
    """Marca os registros feitos por UMA chamada do canal. Reaproveita a marca de quem ja esta chamando."""
    atual = _CHAMADA.get()
    if atual:
        yield atual
        return
    token = _CHAMADA.set(secrets.token_hex(8))
    try:
        yield _CHAMADA.get()
    finally:
        _CHAMADA.reset(token)


def chamada_atual() -> str | None:
    return _CHAMADA.get()


# ------------------------------------------------------------------ conferencia no ponto do disparo (S02-R8)
_CONFERENCIA: contextvars.ContextVar[Callable[[], tuple[bool, str] | None] | None] = contextvars.ContextVar("conferencia_envio", default=None)


@contextmanager
def conferencia(fn: Callable[[], tuple[bool, str] | None]):
    """Quem tem a fila diz como reconferir a entrega (todas as chaves equivalentes e a situacao do item). O canal chama
    `conferir` ja com a trava do envio, porque a decisao tomada antes de entrar nele pode ter envelhecido."""
    token = _CONFERENCIA.set(fn)
    try:
        yield
    finally:
        _CONFERENCIA.reset(token)


def conferir() -> tuple[bool, str] | None:
    """None libera; senao e o resultado que substitui o disparo. So SQLite e diario locais; falha bloqueia."""
    fn = _CONFERENCIA.get()
    if fn is None:
        return None
    try:
        with exclusao_estado():
            return fn()
    except EstadoOcupado:
        return resultado(POSSE, "estado de envio ocupado por outro processo; nada enviado")
    except Exception as exc:  # noqa: BLE001 - sem conferir a fila nao se dispara
        return resultado(ANTES_ENTER, f"fila ou equivalencias nao verificaveis ({type(exc).__name__}); nada enviado")


# ------------------------------------------------------------------ prazo (o envio nunca consome o tempo da coleta)
_PRAZO: contextvars.ContextVar[float | None] = contextvars.ContextVar("prazo_envio", default=None)


@contextmanager
def prazo(segundos: float):
    """Limite de tempo (relogio monotonico) para tudo o que o canal fizer dentro do bloco. Prazos aninhados: vale o menor."""
    fim = time.monotonic() + max(0.0, float(segundos))
    atual = _PRAZO.get()
    token = _PRAZO.set(fim if atual is None else min(atual, fim))
    try:
        yield
    finally:
        _PRAZO.reset(token)


def restante() -> float | None:
    fim = _PRAZO.get()
    return None if fim is None else max(0.0, fim - time.monotonic())


def limitar(segundos: float) -> float:
    r = restante()
    return float(segundos) if r is None else max(0.0, min(float(segundos), r))


# ------------------------------------------------------------------ diario
def _dir():
    return caminhos.radar_dir()


def _arq():
    return _dir() / ARQ_DIARIO


def _arq_pendentes():
    return _dir() / ARQ_PENDENTES


def _agora() -> dt.datetime:
    return dt.datetime.now()


def marca_tempo() -> str:
    return _agora().strftime("%Y-%m-%d %H:%M:%S")


def _ler_registros() -> list[dict[str, Any]]:
    """Todos os registros. Linha final incompleta (queda no meio da gravacao) e ignorada: pela ordem de gravacao ela nunca
    precede um disparo. Linha corrompida no meio, ou erro de leitura, levanta DiarioIlegivel."""
    arq = _arq()
    if not arq.exists():
        return []
    try:
        linhas = arq.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise DiarioIlegivel(type(exc).__name__) from exc
    while linhas and not linhas[-1].strip():
        linhas.pop()
    regs = []
    for i, linha in enumerate(linhas):
        if not linha.strip():
            continue
        try:
            r = json.loads(linha)
            if not isinstance(r, dict) or "chave" not in r or "estado" not in r:
                raise ValueError("registro sem chave/estado")
        except ValueError as exc:
            if i == len(linhas) - 1:
                continue
            raise DiarioIlegivel("linha corrompida no meio do diario") from exc
        regs.append(r)
    return regs


def _ler_pendentes() -> dict[str, dict[str, Any]]:
    arq = _arq_pendentes()
    if not arq.exists():
        return {}
    try:
        dados = json.loads(arq.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DiarioIlegivel("lista de pendencias ilegivel") from exc
    if not isinstance(dados, dict):
        raise DiarioIlegivel("lista de pendencias em formato inesperado")
    return dados


def _gravar_atomico(arq, conteudo: str | bytes) -> None:
    dados = conteudo if isinstance(conteudo, bytes) else conteudo.encode("utf-8")
    tmp = arq.with_name(arq.name + ".tmp")
    with tmp.open("wb") as f:
        f.write(dados)
        f.flush()
        os.fsync(f.fileno())
    for resta in range(100, -1, -1):
        try:
            os.replace(tmp, arq)
            return
        except PermissionError:      # Windows: leitor de fora (antivirus, painel) com o destino aberto
            if not resta:
                raise
            threading.Event().wait(0.02)


# ------------------------------------------------------------------ testemunha SQLite (S02-R3)
def _arq_sombra():
    return _dir() / ARQ_SOMBRA


def _sombra(criar: bool = False):
    arq = _arq_sombra()
    if not criar and not arq.exists():
        return None
    con = sqlite3.connect(str(arq), timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA synchronous=FULL")
    con.execute("CREATE TABLE IF NOT EXISTS registros (id INTEGER PRIMARY KEY AUTOINCREMENT, chave TEXT NOT NULL, "
                "estado TEXT NOT NULL, ts TEXT, dados TEXT NOT NULL)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_reg_chave ON registros(chave, id)")
    return con


def _sombra_gravar(reg: dict[str, Any]) -> None:
    con = _sombra(criar=True)
    try:
        with con:
            con.execute("INSERT INTO registros (chave, estado, ts, dados) VALUES (?,?,?,?)",
                        (reg["chave"], reg["estado"], reg.get("ts"), json.dumps(reg, ensure_ascii=False)))
    finally:
        con.close()


def _sombra_ler(chave_envio: str | None = None) -> list[dict[str, Any]]:
    try:
        con = _sombra()
        if con is None:
            return []
        try:
            q = "SELECT dados FROM registros" + (" WHERE chave = ?" if chave_envio else "") + " ORDER BY id"
            return [json.loads(r[0]) for r in con.execute(q, (chave_envio,) if chave_envio else ())]
        finally:
            con.close()
    except (sqlite3.Error, ValueError) as exc:
        raise DiarioIlegivel("testemunha SQLite do diario ilegivel") from exc


@_sob_exclusao
def _todos_registros(chave_envio: str | None = None) -> list[dict[str, Any]]:
    """Registros do diario E da testemunha SQLite (sem repetir o mesmo registro), para quem precisa do historico inteiro: perder
    `envios.jsonl` nao apaga o que a testemunha duravel guarda. LEVANTA DiarioIlegivel."""
    vistos: set[str] = set()
    saida: list[dict[str, Any]] = []
    for r in [*_ler_registros(), *_sombra_ler(chave_envio)]:
        if chave_envio is not None and r.get("chave") != chave_envio:
            continue
        k = json.dumps(r, sort_keys=True, ensure_ascii=False)
        if k not in vistos:
            vistos.add(k)
            saida.append(r)
    return saida


def _reparar_cauda(arq) -> None:
    """Gravacao interrompida deixa uma linha final sem quebra de linha. Se ela e um registro completo, so falta o `\\n`;
    se e fragmento, descarta (um fragmento nunca precedeu disparo: o disparo so vem depois do fsync). Sem isto, o proximo
    registro seria colado ao fragmento e o diario inteiro viraria ilegivel (bloqueio de todos os envios)."""
    if not arq.exists() or arq.stat().st_size == 0:
        return
    dados = arq.read_bytes()
    if dados.endswith(b"\n"):
        return
    i = dados.rfind(b"\n")
    try:
        r = json.loads(dados[i + 1:].decode("utf-8"))
        completo = isinstance(r, dict) and "chave" in r and "estado" in r
    except (ValueError, UnicodeDecodeError):
        completo = False
    _gravar_atomico(arq, dados + b"\n" if completo else dados[:i + 1])


def _tentativa_atual(regs: list[dict[str, Any]], ent_h: str | None = None, msg: str | None = None) -> list[dict[str, Any]]:
    """Registros da tentativa atual de uma chave, do mais novo para o mais antigo (S02-R10).
    Outro conteudo, outra mensagem, `abortado` ou o comeco (`tentativa`) encerram a busca."""
    saida: list[dict[str, Any]] = []
    for r in reversed(regs):
        if r.get("estado") == "abortado":
            break
        if (ent_h and r.get("ent_h") and r["ent_h"] != ent_h) or (msg and r.get("msg") and r["msg"] != msg):
            break
        saida.append(r)
        if r.get("estado") == "tentativa":
            break
    return saida


def _registros_por_chave(pend: dict[str, Any] | None = None, diario: list[dict[str, Any]] | None = None,
                         sombra: list[dict[str, Any]] | None = None) -> dict[str, list[list[dict[str, Any]]]]:
    """Tudo o que as tres testemunhas guardam, por chave, mantendo a ordem cronologica de cada testemunha. LEVANTA DiarioIlegivel."""
    pend_d = _ler_pendentes() if pend is None else pend
    diario_l = _ler_registros() if diario is None else diario
    sombra_l = _sombra_ler() if sombra is None else sombra
    por: dict[str, list[list[dict[str, Any]]]] = {}
    for k, v in pend_d.items():
        if isinstance(v, dict):
            por.setdefault(k, [[], [], []])[0].append({**v, "chave": k})
    for r in diario_l:
        por.setdefault(r["chave"], [[], [], []])[1].append(r)
    for r in sombra_l:
        por.setdefault(r["chave"], [[], [], []])[2].append(r)
    return por


def _com_origem(reg: dict[str, Any], por: dict[str, list[list[dict[str, Any]]]]) -> dict[str, Any]:
    """Copia sem identidade propria (sem `msg`, `origem_prova` nem `item_fila`) ganha `origem_prova` enquanto a cadeia
    `herdado_de` ainda e legivel, respeitando o limite da tentativa (`tentativa` ou `abortado`) em cada elo. Elo ausente ou
    ciclo: nada se inventa."""
    if not reg.get("herdado_de") or reg.get("msg") or reg.get("origem_prova") or reg.get("item_fila") is not None:
        return reg
    vistos, ant = {reg.get("chave")}, reg["herdado_de"]
    while ant not in vistos:
        vistos.add(ant)
        fontes = por.get(ant)
        if not fontes:
            return reg
        regs = [r for seq in fontes for r in _tentativa_atual(seq, reg.get("ent_h"), reg.get("msg"))]
        if not regs:
            return reg
        for r in regs:
            if r.get("msg"):
                return {**reg, "origem_prova": f"msg:{r['msg']}"}
            if r.get("origem_prova"):
                return {**reg, "origem_prova": r["origem_prova"]}
            if r.get("item_fila") is not None:
                return {**reg, "origem_prova": f"item:{r['item_fila']}"}
        prox = next((r["herdado_de"] for r in regs if r.get("herdado_de")), None)
        if not prox:
            return {**reg, "origem_prova": f"chave:{ant}"}
        ant = prox
    return reg


def _sem_origem(reg: dict[str, Any]) -> bool:
    return all(reg.get(c) is None for c in ORIGEM_CAMPOS)


def _origem_da_tentativa(reg: dict[str, Any], anteriores: list[dict[str, Any]]) -> dict[str, Any]:
    """Origem gravada nos registros anteriores da MESMA chave e da mesma tentativa, do mais novo para o mais antigo (S02-R9).
    Outro conteudo, outra mensagem ou o comeco/fim de outra tentativa encerram a busca: nada se inventa."""
    for r in reversed(anteriores):
        if r.get("estado") in ("tentativa", "abortado") or any(reg.get(c) and r.get(c) and reg[c] != r[c] for c in ("ent_h", "msg")):
            break
        if not _sem_origem(r):
            return {c: r[c] for c in ORIGEM_CAMPOS if r.get(c) is not None}
    return {}


def _com_origem_propria(regs: list[dict[str, Any]], outros: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Registros de uma testemunha, em ordem, com a origem da propria chave (a raiz regravada pela S02-R6 nao a repetia). O
    ultimo registro de cada chave tambem consulta a outra testemunha."""
    hist: dict[str, list[dict[str, Any]]] = {}
    outro: dict[str, list[dict[str, Any]]] = {}
    for r in outros:
        outro.setdefault(r["chave"], []).append(r)
    ultimo = {r["chave"]: i for i, r in enumerate(regs)}
    saida = []
    for i, r in enumerate(regs):
        ch = r["chave"]
        if _sem_origem(r) and r.get("estado") not in ("tentativa", "abortado"):
            achada = _origem_da_tentativa(r, hist.get(ch, [])) or (_origem_da_tentativa(r, outro.get(ch, [])) if ultimo[ch] == i else {})
            if achada:
                r = {**r, **achada}
        hist.setdefault(ch, []).append(r)
        saida.append(r)
    return saida


def _consolidar_testemunhas(pend: dict[str, Any], por: dict[str, list[dict[str, Any]]], diario: list[dict[str, Any]],
                            sombra: list[dict[str, Any]]) -> None:
    """Grava a origem na lista e na testemunha SQLite ANTES de qualquer raiz ser removida. LEVANTA em falha."""
    novo = {}
    for k, v in pend.items():
        if not isinstance(v, dict):
            novo[k] = v
            continue
        base = {**v, "chave": k}
        if _sem_origem(base):      # lista anterior a S02-R7 nao guardava a origem, nem da copia (elo) nem da raiz (item da fila)
            for regs in (diario, sombra):
                achada = _origem_da_tentativa(base, [r for r in regs if r["chave"] == k])
                if achada:
                    base.update(achada)
                    break
        novo[k] = {a: b for a, b in _com_origem(base, por).items() if a != "chave"}
    if novo != pend:
        _gravar_atomico(_arq_pendentes(), json.dumps(novo, ensure_ascii=False, sort_keys=True))
    con = _sombra()
    if con is None:
        return
    try:
        with con:
            linhas = [(rid, json.loads(dados)) for rid, dados in con.execute("SELECT id, dados FROM registros ORDER BY id").fetchall()]
            for (rid, reg), proprio in zip(linhas, _com_origem_propria([r for _i, r in linhas], diario)):
                consolidado = _com_origem(proprio, por)
                if consolidado is not reg:
                    con.execute("UPDATE registros SET dados=? WHERE id=?", (json.dumps(consolidado, ensure_ascii=False), rid))
    finally:
        con.close()


def _compactar() -> None:
    """Reescreve o diario sem perder nenhuma pendencia: mantem todos os registros de chaves pendentes e o ultimo registro
    das resolvidas nos ultimos 30 dias. Se nao der para ler com seguranca, nao compacta."""
    try:
        regs = _ler_registros()
        pend = _ler_pendentes()
        sombra = _sombra_ler()
        por = _registros_por_chave(pend, regs, sombra)
        _consolidar_testemunhas(pend, por, regs, sombra)
    except (DiarioIlegivel, sqlite3.Error, ValueError, OSError):
        return                      # sem consolidar a origem, nenhuma raiz e removida
    regs = [_com_origem(r, por) for r in _com_origem_propria(regs, sombra)]
    ultimo_por: dict[str, dict[str, Any]] = {}
    for r in regs:
        ultimo_por[r["chave"]] = r
    corte = (_agora() - dt.timedelta(days=_GUARDA_RESOLVIDOS_D)).strftime("%Y-%m-%d %H:%M:%S")
    manter = []
    for r in regs:
        ult = ultimo_por[r["chave"]]
        # S02-R5 (B5): contestado nunca e apagado (ainda espera a leitura ao vivo); sem ele a entrega pareceria nunca enviada
        if r["chave"] in pend or ult.get("estado") not in RESOLVIDO or ult.get("estado") == CONTESTADO:
            manter.append(r)
        elif r is ult and str(r.get("ts", "")) >= corte:
            manter.append(r)
    _gravar_atomico(_arq(), "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in manter))
    try:    # a testemunha SQLite segue a mesma regra de retencao (so descarta chave resolvida ha mais de 30 dias)
        con = _sombra()
        if con is not None:
            try:
                # chave pendente em QUALQUER testemunha nunca e apagada (a lista pode divergir do ultimo registro)
                protegidas = sorted(pend)
                marcas = ",".join("?" * len(protegidas))
                with con:
                    con.execute("DELETE FROM registros WHERE chave IN (SELECT chave FROM registros r WHERE id = "
                                "(SELECT MAX(id) FROM registros WHERE chave = r.chave) AND estado IN ('confirmado','reconciliado','abortado') "
                                "AND ts < ?)" + (f" AND chave NOT IN ({marcas})" if protegidas else ""), (corte, *protegidas))
            finally:
                con.close()
    except sqlite3.Error:
        pass


def _origem_anterior(chave_envio: str, pend_ant: dict[str, Any], ent_h: str | None) -> dict[str, Any]:
    """Recupera campos de origem (`herdado_de`, `item_fila`, `origem_prova`) da tentativa atual, inclusive se nao estavam
    em `envios-pendentes.json` (compatibilidade com registros anteriores a S02-R7)."""
    out: dict[str, Any] = {}
    if pend_ant and (not ent_h or not pend_ant.get("ent_h") or pend_ant.get("ent_h") == ent_h):
        for k in ORIGEM_CAMPOS:
            if pend_ant.get(k) is not None:
                out[k] = pend_ant[k]
    if out:
        return out
    try:
        diario_regs = [r for r in _ler_registros() if r.get("chave") == chave_envio]
        sombra_regs = _sombra_ler(chave_envio)
    except DiarioIlegivel:
        return out
    for seq in (diario_regs, sombra_regs):
        for r in _tentativa_atual(seq, ent_h):
            for k in ORIGEM_CAMPOS:
                if r.get(k) is not None and k not in out:
                    out[k] = r[k]
            if out:
                return out
    return out


def marcar(chave_envio: str, estado: str, **campos: Any) -> None:
    """Anexa um registro com fsync (diario e testemunha SQLite) e atualiza a lista de pendencias. LEVANTA em falha: quem vai
    disparar precisa saber que nao registrou. Registros pendentes herdam referencia e origem da entrega atual."""
    with exclusao_estado():
        d = _dir()
        d.mkdir(parents=True, exist_ok=True)
        arq = _arq()
        if arq.exists() and arq.stat().st_size > _MAX_BYTES:
            _compactar()
        _reparar_cauda(arq)
        try:
            pend = _ler_pendentes()
        except DiarioIlegivel:
            pend = None
        anterior = (pend or {}).get(chave_envio) or {}
        ref = {k: anterior[k] for k in REF_CAMPOS if anterior.get(k) is not None} if estado != "tentativa" else {}
        if estado != "tentativa":
            ent_h_ref = campos.get("ent_h") or ref.get("ent_h")
            ref.update(_origem_anterior(chave_envio, anterior, ent_h_ref))
        ref.update({k: v for k, v in campos.items() if v is not None})
        if ref.get("herdado_de") and estado != "tentativa":
            try:
                ref = {k: v for k, v in _com_origem({**ref, "chave": chave_envio}, _registros_por_chave()).items() if k != "chave"}
            except DiarioIlegivel:
                pass                # sem leitura nao se consolida; a copia continua apontando a cadeia
        reg = {"ts": marca_tempo(), "chave": chave_envio, "estado": estado, **ref}
        if _CHAMADA.get():
            reg["chamada"] = _CHAMADA.get()
        with arq.open("a", encoding="utf-8") as f:
            f.write(json.dumps(reg, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            _sombra_gravar(reg)
        except sqlite3.Error as exc:
            if estado in PENDENTE:
                raise OSError("testemunha SQLite do diario indisponivel") from exc   # registrado no diario; o disparo nao segue
        if pend is None:
            if estado in PENDENTE:
                raise OSError("lista de pendencias ilegivel")  # registrado no diario; o disparo nao segue
            return
        if estado in PENDENTE:
            pend[chave_envio] = {k: reg[k] for k in ("ts", "estado", "conflito", *REF_CAMPOS, *ORIGEM_CAMPOS) if k in reg}
        elif estado in RESOLVIDO:
            pend.pop(chave_envio, None)
        else:
            return
        _gravar_atomico(_arq_pendentes(), json.dumps(pend, ensure_ascii=False, sort_keys=True))


def _desde_desfecho(regs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    acum: list[dict[str, Any]] = []
    for r in regs:
        acum = [] if r.get("estado") in RESOLVIDO else acum + [r]
    return acum


@_sob_exclusao
def situacao(chave_envio: str) -> dict[str, Any] | None:
    """Estado atual da chave, sem janela de tempo, combinando as tres testemunhas. Pendente em qualquer uma = pendente;
    confirmado em qualquer uma (e nenhuma pendente) = confirmado. `conflito=True` quando as referencias da tentativa pendente
    divergem entre as testemunhas. LEVANTA DiarioIlegivel quando nao da para saber."""
    regs_a = [r for r in _ler_registros() if r.get("chave") == chave_envio]
    regs_b = _sombra_ler(chave_envio)
    pend = _ler_pendentes().get(chave_envio)
    ultimos = [r[-1] for r in (regs_a, regs_b) if r]
    pendentes_v = [u for u in ultimos if u.get("estado") in PENDENTE]
    if pend is None and not pendentes_v:
        # contestacao ao vivo em qualquer testemunha prevalece sobre a confirmacao antiga (S02-R4, A2)
        cont = [u for u in ultimos if u.get("estado") == CONTESTADO]
        conf = [u for u in ultimos if u.get("estado") in CONFIRMADOS]
        return cont[0] if cont else conf[0] if conf else (ultimos[0] if ultimos else None)
    base = dict(pendentes_v[0]) if pendentes_v else {**(pend or {})}
    if base.get("estado") not in PENDENTE:
        base["estado"] = "incerto"
    fontes = [pend or {}, *reversed(_desde_desfecho(regs_a)), *reversed(_desde_desfecho(regs_b))]
    fontes_origem = [
        pend or {},
        *_tentativa_atual(regs_a, base.get("ent_h"), base.get("msg")),
        *_tentativa_atual(regs_b, base.get("ent_h"), base.get("msg")),
    ]
    for k in REF_CAMPOS:
        if base.get(k) is None:
            for f in fontes:
                if f.get(k) is not None:
                    base[k] = f[k]
                    break
    for k in ORIGEM_CAMPOS:
        if base.get(k) is None:
            for f in fontes_origem:
                if f.get(k) is not None:
                    base[k] = f[k]
                    break
    vistas = [x for x in (*pendentes_v, pend) if x]
    for k in REF_CAMPOS:
        if len({x[k] for x in vistas if x.get(k) is not None}) > 1:
            base["conflito"] = True
    if any(x.get("conflito") is True for x in vistas) or any(r.get("conflito") is True for r in fontes):
        base["conflito"] = True      # conflito herdado de outra chave (S02-R4): continua bloqueado
    base["chave"] = chave_envio
    return base


@_sob_exclusao
def pendentes() -> list[dict[str, Any]]:
    """Chaves sem desfecho comprovado (para a reconciliacao somente leitura)."""
    chaves = set(_ler_pendentes())
    ultimos: dict[str, str] = {}
    for r in _ler_registros():
        ultimos[r["chave"]] = r.get("estado")
    sombra: dict[str, str] = {}
    for r in _sombra_ler():
        sombra[r["chave"]] = r.get("estado")
    # pendente no ULTIMO registro de qualquer das duas testemunhas (um pendente antigo ja resolvido nao conta)
    chaves |= {k for k, e in ultimos.items() if e in PENDENTE} | {k for k, e in sombra.items() if e in PENDENTE}
    return [s for k in sorted(chaves) if (s := situacao(k))]


def contestados() -> list[dict[str, Any]]:
    """Entregas cuja confirmacao foi contestada ao vivo (para a reconciliacao somente leitura reavaliar o destino)."""
    chaves = {r["chave"] for r in _todos_registros()}
    return [s for k in sorted(chaves) if (s := situacao(k)) and s.get("estado") == CONTESTADO]


def marcar_se_pendente(chave_envio: str, lida: dict[str, Any] | None, estado: str, /, **campos: Any) -> bool:
    """Grava so se a tentativa pendente ainda e EXATAMENTE a que foi lida: a referencia completa (mensagem, destino, texto,
    entrega e conta) tem de coincidir, e as testemunhas nao podem divergir entre si. Leitura antiga nunca resolve tentativa
    nova nem apaga pendencia diferente. Serializada sob `exclusao_estado`."""
    with exclusao_estado():
        atual = situacao(chave_envio)
        if not atual or atual.get("estado") not in PENDENTE or atual.get("conflito") or not isinstance(lida, dict):
            return False
        if any(lida.get(k) != atual.get(k) for k in REF_CAMPOS):
            return False
        marcar(chave_envio, estado, **campos)
        return True


def marcar_se_sem_disparo(chave_envio: str, estado: str, /, **campos: Any) -> bool:
    """Grava sob `exclusao_estado` apenas se `chave_envio` ainda nao tem disparo registrado (pendente, confirmado ou contestado)."""
    with exclusao_estado():
        n = situacao(chave_envio)
        if n and n.get("estado") in PENDENTE | CONFIRMADOS | {CONTESTADO}:
            return False
        marcar(chave_envio, estado, **campos)
        return True


def mesma_entrega(reg: dict[str, Any], chave_envio: str, ent_h: str, h_texto: str | None = None) -> bool:
    """O registro e deste conteudo? Registro da S02-R1 (sem `ent_h`): a chave 'outbox:<id>' e de um item so; nas demais
    vale o hash do texto enviado."""
    if reg.get("ent_h"):
        return reg["ent_h"] == ent_h
    return chave_envio.startswith("outbox:") or reg.get("hash_texto") in {ent_h, h_texto or ent_h}


def _situacao_ou_nada(chave_envio: str) -> dict[str, Any] | None:
    try:
        return situacao(chave_envio)
    except DiarioIlegivel:
        return None      # ilegivel: quem decide e o canal, que recusa disparar


def tem_registro(chave_envio: str) -> bool:
    return _situacao_ou_nada(chave_envio) is not None


def pendente(chave_envio: str, ent_h: str | None = None) -> bool:
    """Ha disparo sem desfecho nesta entrega (com `ent_h`, so se for deste conteudo)."""
    s = _situacao_ou_nada(chave_envio) or {}
    return s.get("estado") in PENDENTE and (ent_h is None or mesma_entrega(s, chave_envio, ent_h))


def confirmada(chave_envio: str, ent_h: str, conta_h: str | None = None) -> bool:
    """A entrega ja foi confirmada no diario (recupera queda entre o diario e o banco, sem novo disparo). Com `conta_h`, so
    vale a confirmacao registrada para ESSA conta; registro sem conta nao serve de prova sem a leitura do canal."""
    s = _situacao_ou_nada(chave_envio) or {}
    if s.get("estado") not in CONFIRMADOS or s.get("conflito") or not mesma_entrega(s, chave_envio, ent_h):
        return False
    return conta_h is None or s.get("conta_h") == conta_h


def ler_conta_esperada(arq) -> str | None:
    """Telefone da conta esperada (so digitos) na config privada: `conta_esperada` ou, por compatibilidade, `chat_title`
    quando ele e um telefone. None se nao ha config valida."""
    try:
        if not arq.exists():
            return None
        cfg = json.loads(arq.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(cfg, dict):
        return None
    for chave_cfg in ("conta_esperada", "chat_title"):
        dig = re.sub(r"\D", "", str(cfg.get(chave_cfg) or ""))
        if 10 <= len(dig) <= 15:
            return dig
    return None


def conta_esperada_h() -> str | None:
    """Hash da conta autorizada na configuracao privada. S02-R4: le o arquivo direto, sem depender de o canal ter sido
    importado (CLI, `radar fila`, `ativacao` e o proprio canal como __main__ chegam aqui sem ele). Se o canal ja foi carregado,
    vale o caminho que ele usa (o mesmo arquivo; nos testes, o simulado)."""
    mod = sys.modules.get("scripts.rastrear_robos_bf") or sys.modules.get("__main__")
    arq = getattr(mod, "CONFIG_PATH", None) if mod is not None and hasattr(mod, "carregar_destino_config") else None
    dig = ler_conta_esperada(arq if arq is not None else caminhos.config_conta_zap())
    return hash_id(dig) if dig else None


def sem_saldo(info: Any) -> bool:
    """O prazo do ciclo acabou: resultado de espera (tempo, posse, trava ou sessao) com o saldo abaixo da folga minima, mesmo
    que o tempo tenha acabado DENTRO do canal. Nada saiu, nao foi tentativa de entrega e nao gasta o contador do item."""
    r = restante()
    return codigo(info) in (TEMPO, POSSE, SESSAO) and r is not None and r < FOLGA_MINIMA_S


def hashes_de_corpo(corpo: str) -> set[str]:
    """Assinaturas com que um texto do chat pode corresponder a uma entrega: o texto inteiro e, se ele comeca com o rotulo de
    reenvio ou de alerta revalidado, o conteudo depois do rotulo."""
    hs = {hash_texto(corpo)}
    txt = str(corpo)
    if txt.startswith(PREFIXOS_REENVIO) and "\n\n" in txt:
        hs.add(hash_texto(txt.split("\n\n", 1)[1]))
    return hs


def confirmada_offline(reg: dict[str, Any] | None, chave_envio: str, ent_h: str, conta_h: str | None) -> bool:
    """Rotas sem leitura do canal (fila, CLI, recuperacao com aba ocupada): a entrega esta confirmada com prova compativel? Uma
    confirmacao contestada ao vivo por esta mesma conta (ex.: lid trocado) nunca e promovida offline (S02-R4, A2)."""
    if not reg or reg.get("conflito") or not mesma_entrega(reg, chave_envio, ent_h):
        return False
    if reg.get("estado") == CONTESTADO:
        if not conta_h or reg.get("visto_conta_h") in (None, conta_h):
            return False
    elif reg.get("estado") not in CONFIRMADOS:
        return False
    return prova_compativel(reg, conta_h)


def prova_compativel(reg: dict[str, Any] | None, conta_h: str | None, alvos_h: set[str] | None = None) -> bool:
    """Registro confirmado serve de prova NESTA conta e NESTE destino? Conta: `conta_h` do registro igual a conta atual;
    sem `conta_h` (S02-R1) so vale se o destino registrado e um chat proprio desta conta lido agora (`alvos_h`). Destino:
    `alvo_h` obrigatorio; com a leitura ao vivo (`alvos_h`) tem de ser um dos chats proprios atuais. Sem `alvos_h` (rota
    offline) nao da para ver o chat atual: confere so conta e presenca do destino registrado."""
    if not reg or not conta_h or not reg.get("alvo_h"):
        return False
    if reg.get("conta_h") and reg["conta_h"] != conta_h:
        return False
    if alvos_h is not None:
        return reg["alvo_h"] in alvos_h
    return bool(reg.get("conta_h"))


def herdar(nova: str, antiga: str, ent_h: str) -> bool:
    """Copia para a chave `nova` a prova (pendente ou confirmada) da chave `antiga`, sem apagar a original. Nunca toca o que
    `nova` ja tem de disparo. Serializada sob `exclusao_estado` para evitar corrida entre leitura e gravacao."""
    with exclusao_estado():
        try:
            a, n = situacao(antiga), situacao(nova)
        except DiarioIlegivel:
            return False
        if not a or a.get("estado") not in PENDENTE | CONFIRMADOS | {CONTESTADO}:
            return False
        a_pend = a["estado"] in PENDENTE
        # S02-R6 (C2): a chave nova que ja tem disparo registrado (pendente, confirmado ou contestado) nunca e sobrescrita
        if n and n.get("estado") in PENDENTE | CONFIRMADOS | {CONTESTADO}:
            return False
        ref = {k: a[k] for k in REF_CAMPOS if a.get(k) is not None}
        ref["ent_h"] = ent_h
        extra: dict[str, Any] = {}
        if a.get("item_fila") is not None:
            extra["item_fila"] = a["item_fila"]
        if a.get("origem_prova") is not None:
            extra["origem_prova"] = a["origem_prova"]
        if a.get("conflito"):
            extra["conflito"] = True          # a divergencia da chave antiga continua bloqueando a nova (S02-R4, A5)
        if a["estado"] == CONTESTADO and a.get("visto_conta_h"):
            extra["visto_conta_h"] = a["visto_conta_h"]
        estado = "incerto" if a_pend else (CONTESTADO if a["estado"] == CONTESTADO else "confirmado")
        marcar(nova, estado, via="herdado", herdado_de=antiga, **extra, **ref)
        return True


@_sob_exclusao
def msg_reivindicada(chave_envio: str, msg: str | None, alvo_h: str | None) -> str | None:
    """Outra entrega (outra chave) ja registrou ESTA mesma mensagem do chat (pendente ou confirmada)? Uma mensagem so prova
    uma entrega. Copias herdadas da mesma entrega (qualquer cadeia de heranca) nao contam. Devolve a chave concorrente."""
    if not msg:
        return None
    todos = _todos_registros()            # diario E testemunha SQLite (S02-R4, A5): perder o diario nao libera a mensagem
    todos += [{**v, "chave": k} for k, v in _ler_pendentes().items() if isinstance(v, dict)]
    # S02-R5 (B4): a mesma entrega pode ter passado por varias chaves (outbox:1 -> alerta: -> candidato:); todas as ligadas por
    # heranca, em qualquer numero de saltos e nos dois sentidos, sao a mesma entrega
    ligadas: dict[str, set[str]] = {}
    for r in todos:
        a, b = r.get("chave"), r.get("herdado_de")
        if a and b:
            ligadas.setdefault(a, set()).add(b)
            ligadas.setdefault(b, set()).add(a)
    mesma, fila = {chave_envio}, [chave_envio]
    while fila:
        for v in ligadas.get(fila.pop(), ()):
            if v not in mesma:
                mesma.add(v)
                fila.append(v)
    for r in todos:
        ch = r.get("chave")
        if ch in mesma:
            continue
        if r.get("msg") == msg and (alvo_h is None or r.get("alvo_h") in (None, alvo_h)) and r.get("estado") in PENDENTE | CONFIRMADOS | {CONTESTADO}:
            return str(ch)
    return None


_SO_LEITURA: contextvars.ContextVar[bool] = contextvars.ContextVar("envio_so_leitura", default=False)


@contextlib.contextmanager
def so_leitura():
    """Dentro do bloco o canal pode LER e confirmar o que ja saiu, mas nunca dispara mensagem nova (o item esta bloqueado por
    disparo anterior sem desfecho e nao passou pela revalidacao nem pelo rotulo de reenvio)."""
    tok = _SO_LEITURA.set(True)
    try:
        yield
    finally:
        _SO_LEITURA.reset(tok)


def so_leitura_ativo() -> bool:
    return _SO_LEITURA.get()


def estado_na_chamada(chave_envio: str, marca: str | None) -> str | None:
    """'pendente' se ha disparo sem desfecho (desta chamada ou anterior, ou diario ilegivel); 'confirmado' se ESTA chamada
    confirmou; None caso contrario."""
    try:
        atual = situacao(chave_envio)
        regs = [r for r in _todos_registros(chave_envio) if marca and r.get("chamada") == marca] if marca else []
    except DiarioIlegivel:
        return "pendente"
    if atual and atual.get("estado") in PENDENTE:
        return "pendente"
    if regs and regs[-1].get("estado") in CONFIRMADOS:
        return "confirmado"
    return None


def ultimo(chave_envio: str, janela_h: float | None = None) -> dict[str, Any] | None:  # noqa: ARG001 - sem janela desde a S02-R1
    """Compatibilidade: situacao atual da chave (diario ilegivel vira registro 'ilegivel')."""
    try:
        return situacao(chave_envio)
    except DiarioIlegivel:
        return {"estado": "ilegivel"}


# ------------------------------------------------------------------ chamada segura para os consumidores
def chamar(enviar_fn: Callable[[str], tuple[bool, str]], texto: str, chave_envio: str | None = None, *,
           conteudo: str | None = None) -> tuple[bool, str]:
    """Chama o canal com a entrega definida e nunca levanta. `ok` devolvido e sempre booleano.

    - excecao do canal: o diario decide. Confirmado nesta chamada continua confirmado (erro so na limpeza); disparo sem
      desfecho vira incerto; sem registro, e falha anterior ao envio.
    - retorno fora do formato, `ok` que nao e booleano ou codigo incoerente com `ok` viram incerto.
    - falha de posse, sessao ou prazo nao apaga incerteza anterior: com disparo pendente o resultado e incerto.
    - canal sem codigo (adaptadores antigos e testes) segue a semantica booleana de sempre."""
    ch = chave_envio or chave_atual(texto)
    with chave(ch, conteudo), chamada() as marca:
        try:
            ret = enviar_fn(texto)
        except Exception as exc:  # noqa: BLE001 - o canal nao pode derrubar quem chamou
            nome = type(exc).__name__
            st = estado_na_chamada(ch, marca)
            if st == "confirmado":
                return resultado(CONFIRMADO, f"confirmado no diario; erro depois da confirmacao ({nome}) ignorado")
            if st == "pendente":
                return resultado(INCERTO, f"excecao no canal com disparo sem desfecho ({nome}); nao repetir sem reconciliar")
            cod = TEMPO if "timeout" in nome.lower() else ANTES_ENTER
            return resultado(cod, f"excecao no canal antes do envio ({nome})")
    if not (isinstance(ret, (tuple, list)) and len(ret) == 2) or type(ret[0]) is not bool:
        return resultado(INCERTO, "retorno invalido do canal; tratado como incerto")
    ok, info = ret
    cod = codigo(info)
    if cod is not None and (cod == CONFIRMADO) != ok:
        return resultado(INCERTO, f"resultado incoerente do canal (ok={ok} com codigo {cod}); tratado como incerto")
    if not ok and cod != INCERTO and pendente(ch):
        return resultado(INCERTO, f"ha disparo anterior sem desfecho; a falha atual ({cod or 'sem codigo'}) nao o resolve")
    return ok, str(info)


def desfecho_na_fila(info: Any) -> str | None:
    """Desfecho com que um item entra ou fica na fila: incerto nao fica pendente; duplicado sai como descartado."""
    if e_incerto(info):
        return DESFECHO_INCERTO
    return DESFECHO_DUPLICATA if codigo(info) == DUPLICADO else None
