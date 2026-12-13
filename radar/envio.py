"""Contrato do envio ao WhatsApp (S02, entrega segura; S02-R1, correcoes da revisao).

O canal continua devolvendo a tupla `(ok, info)` que todos os consumidores ja usam, mas `info` comeca com um codigo:

    [confirmado]          a mensagem com o id desta tentativa esta no chat proprio, aceita pelo servico (ok=True)
    [sessao_indisponivel] aba, navegador, wa-js ou login fora; nada foi enviado
    [tempo_esgotado]      algo antes do envio passou do tempo (ou o prazo do ciclo acabou); nada foi enviado
    [destino_ausente]     conta esperada nao configurada ou chat proprio nao achado
    [destino_ambiguo]     conta logada diferente da esperada, ou destino fora da identidade da conta
    [falha_antes_envio]   recusa comprovadamente anterior ao disparo (diario ilegivel, id invalido etc.)
    [posse_ocupada]       trava de envio ou posse da aba indisponivel (ocupada, auxiliar ausente, sem resposta)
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
"""

from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import json
import os
import re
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
CODIGOS = (CONFIRMADO, SESSAO, TEMPO, DESTINO_AUSENTE, DESTINO_AMBIGUO, ANTES_ENTER, POSSE, INCERTO)
# Comprovadamente antes do disparo: a fila pode tentar de novo sem risco de duplicar.
ANTES_DO_ENTER = frozenset({SESSAO, TEMPO, DESTINO_AUSENTE, DESTINO_AMBIGUO, ANTES_ENTER, POSSE})

DESFECHO_INCERTO = "incerto_aguarda_reconciliacao"
ARQ_DIARIO = "envios.jsonl"
ARQ_PENDENTES = "envios-pendentes.json"
# Estados do diario. 'enter' e o registro da S02 (antes do Enter), tratado como tentativa sem referencia de mensagem.
PENDENTE = frozenset({"tentativa", "enter", "incerto"})
CONFIRMADOS = frozenset({"confirmado", "reconciliado"})
RESOLVIDO = CONFIRMADOS | {"abortado"}
REF_CAMPOS = ("msg", "alvo_h", "hash_texto")
_MAX_BYTES = 512_000
_GUARDA_RESOLVIDOS_D = 30
_RE_COD = re.compile(r"^\[(\w+)\]")


class DiarioIlegivel(Exception):
    """O diario nao pode ser lido com seguranca: nenhum disparo ate conferir."""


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


@contextmanager
def chave(valor: str):
    """Define a chave das tentativas feitas dentro do bloco (ex.: 'outbox:12'). A mesma chave nunca dispara duas vezes."""
    token = _CHAVE.set(valor)
    try:
        yield valor
    finally:
        _CHAVE.reset(token)


def chave_atual(texto: str) -> str:
    return _CHAVE.get() or f"texto:{hash_texto(texto)}"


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


def _gravar_atomico(arq, conteudo: str) -> None:
    tmp = arq.with_name(arq.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(conteudo)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, arq)


def _compactar() -> None:
    """Reescreve o diario sem perder nenhuma pendencia: mantem todos os registros de chaves pendentes e o ultimo registro
    das resolvidas nos ultimos 30 dias. Se nao der para ler com seguranca, nao compacta."""
    try:
        regs = _ler_registros()
        pend = _ler_pendentes()
    except DiarioIlegivel:
        return
    ultimo_por: dict[str, dict[str, Any]] = {}
    for r in regs:
        ultimo_por[r["chave"]] = r
    corte = (_agora() - dt.timedelta(days=_GUARDA_RESOLVIDOS_D)).strftime("%Y-%m-%d %H:%M:%S")
    manter = []
    for r in regs:
        ult = ultimo_por[r["chave"]]
        if r["chave"] in pend or ult.get("estado") not in RESOLVIDO:
            manter.append(r)
        elif r is ult and str(r.get("ts", "")) >= corte:
            manter.append(r)
    _gravar_atomico(_arq(), "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in manter))


def marcar(chave_envio: str, estado: str, **campos: Any) -> None:
    """Anexa um registro com fsync e atualiza a lista de pendencias. LEVANTA em falha: quem vai disparar precisa saber que
    nao registrou. Registros pendentes herdam a referencia (mensagem, destino, texto) do registro anterior da chave."""
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    arq = _arq()
    if arq.exists() and arq.stat().st_size > _MAX_BYTES:
        _compactar()
    try:
        pend = _ler_pendentes()
    except DiarioIlegivel:
        pend = None
    anterior = (pend or {}).get(chave_envio) or {}
    ref = {k: anterior[k] for k in REF_CAMPOS if anterior.get(k) is not None} if estado != "tentativa" else {}
    ref.update({k: v for k, v in campos.items() if v is not None})
    reg = {"ts": marca_tempo(), "chave": chave_envio, "estado": estado, **ref}
    with arq.open("a", encoding="utf-8") as f:
        f.write(json.dumps(reg, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    if pend is None:
        if estado in PENDENTE:
            raise OSError("lista de pendencias ilegivel")  # registrado no diario; o disparo nao segue
        return
    if estado in PENDENTE:
        pend[chave_envio] = {k: reg[k] for k in ("ts", "estado", *REF_CAMPOS) if k in reg}
    elif estado in RESOLVIDO:
        pend.pop(chave_envio, None)
    else:
        return
    _gravar_atomico(_arq_pendentes(), json.dumps(pend, ensure_ascii=False, sort_keys=True))


def situacao(chave_envio: str) -> dict[str, Any] | None:
    """Estado atual da chave, sem janela de tempo. Pendente se o ultimo registro do diario OU a lista de pendencias disser
    pendente. LEVANTA DiarioIlegivel quando nao da para saber."""
    regs = [r for r in _ler_registros() if r.get("chave") == chave_envio]
    pend = _ler_pendentes().get(chave_envio)
    ult = regs[-1] if regs else None
    if pend is None and (ult is None or ult.get("estado") not in PENDENTE):
        return ult
    # Pendente. A referencia do disparo vem da lista de pendencias ou dos registros desde o ultimo desfecho (nunca de uma
    # tentativa anterior ja resolvida).
    desde_desfecho = []
    for r in regs:
        desde_desfecho = [] if r.get("estado") in RESOLVIDO else desde_desfecho + [r]
    base = dict(ult) if ult and ult.get("estado") in PENDENTE else {**(pend or {})}
    if base.get("estado") not in PENDENTE:
        base["estado"] = "incerto"
    for k in REF_CAMPOS:
        if base.get(k) is None:
            for fonte in [pend or {}, *reversed(desde_desfecho)]:
                if fonte.get(k) is not None:
                    base[k] = fonte[k]
                    break
    base["chave"] = chave_envio
    return base


def pendentes() -> list[dict[str, Any]]:
    """Chaves sem desfecho comprovado (para a reconciliacao somente leitura)."""
    chaves = set(_ler_pendentes())
    ultimos: dict[str, str] = {}
    for r in _ler_registros():
        ultimos[r["chave"]] = r.get("estado")
    chaves |= {k for k, e in ultimos.items() if e in PENDENTE}
    return [s for k in sorted(chaves) if (s := situacao(k))]


def estado_desde(chave_envio: str, desde: str) -> str | None:
    """'confirmado' se a chave foi confirmada desde `desde`; 'pendente' se ha disparo sem desfecho desde entao (ou o diario
    nao pode ser lido); None se nada foi registrado nesse intervalo."""
    try:
        regs = [r for r in _ler_registros() if r.get("chave") == chave_envio and str(r.get("ts", "")) >= desde]
        pend = _ler_pendentes().get(chave_envio)
    except DiarioIlegivel:
        return "pendente"
    if regs and regs[-1].get("estado") in CONFIRMADOS:
        return "confirmado"
    if (regs and regs[-1].get("estado") in PENDENTE) or (pend and str(pend.get("ts", "")) >= desde):
        return "pendente"
    return None


def houve_enter_desde(chave_envio: str, desde: str) -> bool:
    """Compatibilidade com a S02: houve disparo sem desfecho comprovado desde `desde`."""
    return estado_desde(chave_envio, desde) == "pendente"


def ultimo(chave_envio: str, janela_h: float | None = None) -> dict[str, Any] | None:  # noqa: ARG001 - sem janela desde a S02-R1
    """Compatibilidade: situacao atual da chave (diario ilegivel vira registro 'ilegivel')."""
    try:
        return situacao(chave_envio)
    except DiarioIlegivel:
        return {"estado": "ilegivel"}


# ------------------------------------------------------------------ chamada segura para os consumidores
def chamar(enviar_fn: Callable[[str], tuple[bool, str]], texto: str, chave_envio: str | None = None) -> tuple[bool, str]:
    """Chama o canal com a chave definida e nunca levanta.

    - excecao do canal: o diario decide. Confirmado nesta chamada continua confirmado (erro so na limpeza); disparo sem
      desfecho vira incerto; sem registro, e falha anterior ao envio.
    - resultado com codigo incoerente com `ok` vira incerto: nunca confirma nem homologa entrega.
    - canal sem codigo (adaptadores antigos e testes) segue a semantica booleana de sempre."""
    ch = chave_envio or chave_atual(texto)
    inicio = marca_tempo()
    with chave(ch):
        try:
            ok, info = enviar_fn(texto)
        except Exception as exc:  # noqa: BLE001 - o canal nao pode derrubar quem chamou
            nome = type(exc).__name__
            st = estado_desde(ch, inicio)
            if st == "confirmado":
                return resultado(CONFIRMADO, f"confirmado no diario; erro depois da confirmacao ({nome}) ignorado")
            if st == "pendente":
                return resultado(INCERTO, f"excecao no canal depois do disparo ({nome}); nao repetir sem reconciliar")
            cod = TEMPO if "timeout" in nome.lower() else ANTES_ENTER
            return resultado(cod, f"excecao no canal antes do envio ({nome})")
    cod = codigo(info)
    if cod is None:
        return bool(ok), str(info)
    if (cod == CONFIRMADO) != (ok is True):
        return resultado(INCERTO, f"resultado incoerente do canal (ok={bool(ok)} com codigo {cod}); tratado como incerto")
    return bool(ok), str(info)


def desfecho_na_fila(info: Any) -> str | None:
    """Desfecho com que um item entra ou fica na fila: incerto nao fica pendente."""
    return DESFECHO_INCERTO if e_incerto(info) else None
