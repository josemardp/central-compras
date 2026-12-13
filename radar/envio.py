"""Contrato do envio ao WhatsApp (S02, entrega segura).

O canal continua devolvendo a tupla `(ok, info)` que todos os consumidores ja usam, mas `info` comeca com um codigo:

    [confirmado]          nova mensagem de saida compativel achada no chat proprio, aceita pelo servico (ok=True)
    [sessao_indisponivel] aba, navegador, wa-js ou login fora; nada foi digitado
    [tempo_esgotado]      algo antes do Enter passou do tempo; nada foi enviado
    [destino_ausente]     conta esperada nao configurada ou chat proprio nao achado
    [destino_ambiguo]     conta logada diferente da esperada, ou a conversa aberta nao e o chat proprio
    [falha_antes_envio]   caixa nao ficou pronta, rascunho preexistente, texto divergiu, conversa mudou: Enter NAO apertado
    [posse_ocupada]       trava de envio ou posse da aba com outra sessao
    [incerto]             Enter apertado (ou pode ter sido) sem confirmacao: NUNCA repetir automaticamente

`ok=True` so com `[confirmado]`. Incerto nao e reenviado pelo laco nem pela fila ate reconciliar.

Diario (`envios.jsonl` na pasta privada do radar): antes de apertar Enter o canal grava `enter` com a chave da tentativa e o
hash do texto; depois grava `confirmado` ou `incerto`. Se o processo morrer no meio, a proxima tentativa com a mesma chave
encontra `enter` e so pode reconciliar (procurar a mensagem no chat), nunca apertar Enter de novo. O diario guarda chave,
estado, hash e horario: nunca texto, contato ou telefone.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import json
import os
import re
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
# Comprovadamente antes do Enter: a fila pode tentar de novo sem risco de duplicar.
ANTES_DO_ENTER = frozenset({SESSAO, TEMPO, DESTINO_AUSENTE, DESTINO_AMBIGUO, ANTES_ENTER, POSSE})

DESFECHO_INCERTO = "incerto_aguarda_reconciliacao"
ARQ_DIARIO = "envios.jsonl"
JANELA_DIARIO_H = 72.0
_MAX_BYTES = 512_000
_RE_COD = re.compile(r"^\[(\w+)\]")


def resultado(codigo: str, motivo: str) -> tuple[bool, str]:
    assert codigo in CODIGOS, codigo
    return codigo == CONFIRMADO, f"[{codigo}] {motivo}"


def codigo(info: Any) -> str | None:
    m = _RE_COD.match(str(info or ""))
    return m.group(1) if m and m.group(1) in CODIGOS else None


def e_incerto(info: Any) -> bool:
    return codigo(info) == INCERTO


def normalizar(texto: str) -> str:
    """Assinatura tolerante: sem marcas de negrito e com espacos e quebras colapsados. O WhatsApp pode ajustar espacos ao
    gravar a mensagem; o conteudo continua sendo conferido palavra por palavra."""
    return re.sub(r"\s+", " ", str(texto).replace("*", "")).strip()


def hash_texto(texto: str) -> str:
    return hashlib.sha256(normalizar(texto).encode("utf-8")).hexdigest()[:24]


# ------------------------------------------------------------------ chave da tentativa
_CHAVE: contextvars.ContextVar[str | None] = contextvars.ContextVar("chave_envio", default=None)


@contextmanager
def chave(valor: str):
    """Define a chave das tentativas feitas dentro do bloco (ex.: 'outbox:12'). A mesma chave nunca aperta Enter duas vezes."""
    token = _CHAVE.set(valor)
    try:
        yield valor
    finally:
        _CHAVE.reset(token)


def chave_atual(texto: str) -> str:
    return _CHAVE.get() or f"texto:{hash_texto(texto)}"


# ------------------------------------------------------------------ diario
def _arq():
    return caminhos.radar_dir() / ARQ_DIARIO


def _agora() -> dt.datetime:
    return dt.datetime.now()


def marcar(chave_envio: str, estado: str, **campos: Any) -> None:
    """Anexa um registro e forca a gravacao no disco. LEVANTA em falha: quem vai apertar Enter precisa saber que nao registrou."""
    arq = _arq()
    arq.parent.mkdir(parents=True, exist_ok=True)
    if arq.exists() and arq.stat().st_size > _MAX_BYTES:
        linhas = arq.read_text(encoding="utf-8").splitlines()[-2000:]
        arq.write_text("\n".join(linhas) + "\n", encoding="utf-8")
    reg = {"ts": _agora().strftime("%Y-%m-%d %H:%M:%S"), "chave": chave_envio, "estado": estado, **campos}
    with arq.open("a", encoding="utf-8") as f:
        f.write(json.dumps(reg, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def ultimo(chave_envio: str, janela_h: float = JANELA_DIARIO_H) -> dict[str, Any] | None:
    """Ultimo registro da chave dentro da janela. Diario ilegivel devolve um registro 'ilegivel' (tratado como incerto)."""
    arq = _arq()
    if not arq.exists():
        return None
    corte = (_agora() - dt.timedelta(hours=janela_h)).strftime("%Y-%m-%d %H:%M:%S")
    achado = None
    try:
        for linha in arq.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(linha)
            except ValueError:
                continue
            if r.get("chave") == chave_envio and str(r.get("ts", "")) >= corte:
                achado = r
    except OSError:
        return {"estado": "ilegivel"}
    return achado


def houve_enter_desde(chave_envio: str, desde: str) -> bool:
    r = ultimo(chave_envio)
    return bool(r and r.get("estado") in ("enter", "incerto", "ilegivel") and str(r.get("ts", "")) >= desde)


# ------------------------------------------------------------------ chamada segura para os consumidores
def chamar(enviar_fn: Callable[[str], tuple[bool, str]], texto: str, chave_envio: str | None = None) -> tuple[bool, str]:
    """Chama o canal com a chave definida e nunca levanta. Excecao do canal so vira falha 'antes do Enter' se o diario provar
    que nao houve Enter nesta chamada; senao e incerta."""
    ch = chave_envio or chave_atual(texto)
    inicio = _agora().strftime("%Y-%m-%d %H:%M:%S")
    with chave(ch):
        try:
            ok, info = enviar_fn(texto)
        except Exception as exc:  # noqa: BLE001 - o canal nao pode derrubar quem chamou
            if houve_enter_desde(ch, inicio):
                return resultado(INCERTO, f"excecao no canal depois do Enter ({type(exc).__name__}); nao repetir sem reconciliar")
            cod = TEMPO if "timeout" in type(exc).__name__.lower() else ANTES_ENTER
            return resultado(cod, f"excecao no canal antes do Enter ({type(exc).__name__})")
    return bool(ok), str(info)


def desfecho_na_fila(info: Any) -> str | None:
    """Desfecho com que um item entra ou fica na fila: incerto nao fica pendente."""
    return DESFECHO_INCERTO if e_incerto(info) else None
