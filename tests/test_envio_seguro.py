"""S02 e S02-R1: entrega segura no WhatsApp com transporte e pagina SIMULADOS.

A aba falsa responde as operacoes que a PortaPlaywright pede pela wa-js (`evaluate`): estado, chats, gerar_id, enviar e msg
(S02-R1), e ainda as da S02 (abrir, mensagens, busca, caixa de texto e teclado), para que o mesmo arquivo rode contra o codigo
anterior e mostre a diferenca. A operacao `enviar` segue o contrato da ponte (conferencia antes do disparo, sem criar chat);
o JS real da ponte e exercitado a parte em test_envio_r1.PonteJsTest. Telefone, ids e titulos sao ficticios. Sem WhatsApp real.
Regressao de C1 a C4 da simulacao da S01 (dados/docs/radar-s01/simulacao_s01.py) mais os cenarios da S02.
"""

import contextlib
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from radar import ciclo, db, envio, outbox
from scripts import rastrear_robos_bf as rr

TELEFONE_CFG = "+55 00 9000-0000"         # ficticio
CONTA = "550090000000@c.us"
LID = "90001@lid"
MARCADORES_PROIBIDOS = ("550090000000", "9000-0000", "90001", "@josemar_ficticio", "Homonimo Ficticio",
                        "CORPO_SINTETICO")


import itertools as _itertools

_SEQ_IDS = _itertools.count(1)


class AbaFalsa:
    """Estado minimo do WhatsApp Web: conta, conversas, conversa aberta, busca, rascunho por conversa, mensagens."""

    def __init__(self):
        self.pronto = True
        self.conta, self.lid = CONTA, LID
        self.chats = {}
        self.ativo = None
        self.busca = "busca anterior do usuario"
        self.composer_visivel = True
        self.enter_envia = True
        self.acks = [1]                     # acks que a mensagem nova mostra a cada leitura (o ultimo fica)
        self.falha_ao_ler_depois_do_enter = False
        self.gancho_pre_enter = None        # roda na 1a leitura de estado depois de digitar (troca de chat, edicao)
        self.ajuste_corpo = None            # como o servico grava o corpo (ex.: espacos ajustados)
        self.acoes = Counter()
        self.ganchos = {}                   # op -> fn(aba), chamado antes de responder a operacao (S02-R1)
        self.falha_no_disparo = False       # a ponte levanta depois de disparar (resultado incerto)
        self._sel = False
        self._seq = 0
        self.sufixo_id = ""                 # o WhatsApp real pode terminar o id do chat consigo mesmo em "_out" (S02-R2)

    def chat(self, cid, titulo, t=100, rascunho=None):
        self.chats[cid] = {"titulo": titulo, "t": t, "msgs": [], "rascunho": list(rascunho or [])}
        return self

    # ---------- wa-js
    def js(self, a):
        op = a["op"]
        if op in self.ganchos:
            self.ganchos[op](self)
        if op == "estado":
            if self.acoes["digitar"] and self.gancho_pre_enter and not self.acoes["gancho"]:
                self.acoes["gancho"] += 1
                self.gancho_pre_enter(self)
            if not self.pronto:
                return {"pronto": False}
            return {"pronto": True, "autenticado": True, "conta": self.conta, "lid": self.lid, "ativo": self.ativo}
        if op == "chats":
            return [{"id": cid, "t": c["t"]} for cid, c in self.chats.items() if cid in a["ids"]]
        if op == "abrir":
            self.acoes["abrir"] += 1
            if a["id"] in self.chats:
                self.ativo = a["id"]
            return self.ativo
        if op == "mensagens":
            if self.falha_ao_ler_depois_do_enter and self.acoes["enter"]:
                raise TimeoutError("Timeout 30000ms exceeded (simulado)")
            out = []
            for m in self.chats.get(a["id"], {}).get("msgs", [])[-a["n"]:]:
                if len(m["acks"]) > 1:
                    m["acks"].pop(0)
                out.append({"id": m["id"], "fromMe": m["fromMe"], "t": m["t"], "ack": m["acks"][0], "body": m["body"]})
            return out
        if op == "busca":
            return self.busca
        if op == "gerar_id":
            if not self.pronto:
                raise RuntimeError("wa-js nao pronta")
            self.acoes["gerar_id"] += 1
            self._seq = next(_SEQ_IDS)         # unico no processo: ids reaproveitados entre testes eram so artefato do falso
            return f"true_{a['id']}_G{self._seq:06d}AB{self.sufixo_id}"
        if op == "enviar":
            return self._enviar(a)
        if op == "recentes":            # S02-R4: leitura do chat proprio antes do disparo (so le; nao mexe nos acks)
            self.acoes["recentes"] += 1
            return [{"id": m["id"], "t": m["t"], "ack": m["acks"][0], "body": m["body"]}
                    for m in self.chats.get(a["id"], {}).get("msgs", []) if m["fromMe"] and m["t"] >= a.get("desde", 0)][-a.get("n", 50):]
        if op == "msg":
            if self.falha_ao_ler_depois_do_enter and self.disparos():
                raise TimeoutError("Timeout 30000ms exceeded (simulado)")
            for cid, c in self.chats.items():
                for m in c["msgs"]:
                    if m["id"] == a["id"]:
                        if len(m["acks"]) > 1:
                            m["acks"].pop(0)
                        return {"existe": True, "id": m["id"], "fromMe": m["fromMe"], "remote": cid, "ack": m["acks"][0], "body": m["body"]}
            return {"existe": False}
        raise AssertionError(op)

    def _enviar(self, a):
        """Contrato da ponte: confere tudo antes de disparar e nunca cria chat. Dispara no id pedido, nao no foco."""
        if not self.pronto:
            return {"enviado": False, "motivo": "nao_pronta"}
        dig = self.conta.split("@")[0].split(":")[0] if self.conta.endswith("@c.us") else ""
        if not a.get("conta") or dig != a["conta"]:
            return {"enviado": False, "motivo": "conta"}
        proprios = [x for x in (f"{dig}@c.us" if dig else None, self.lid if str(self.lid).endswith("@lid") else None) if x]
        if a["id"] not in proprios:
            return {"enviado": False, "motivo": "fora_da_identidade"}
        if a["id"] not in self.chats:
            return {"enviado": False, "motivo": "chat_ausente"}
        if not str(a.get("msg_id", "")).startswith(f"true_{a['id']}_"):
            return {"enviado": False, "motivo": "id_invalido"}
        if any(m["id"] == a["msg_id"] for c in self.chats.values() for m in c["msgs"]):
            return {"enviado": False, "motivo": "id_ja_usado"}
        self.acoes["enviar"] += 1
        if self.enter_envia:
            self.chats[a["id"]]["msgs"].append({"id": a["msg_id"], "fromMe": True, "t": int(dt.datetime.now().timestamp()),
                                                "acks": list(self.acks), "body": (self.ajuste_corpo or (lambda b: b))(a["texto"])})
        if self.falha_no_disparo:
            raise TimeoutError("Timeout 30000ms exceeded (simulado, depois do disparo)")
        return {"enviado": True, "id": a["msg_id"]}

    def disparos(self):
        """Envios efetivamente tentados: Enter (S02) ou disparo pela ponte (S02-R1)."""
        return self.acoes["enter"] + self.acoes["enviar"]

    def escritas(self):
        """Qualquer acao que mexe na aba: abrir conversa, teclado, limpeza ou disparo."""
        return sum(self.acoes[k] for k in ("abrir", "digitar", "teclado", "limpar", "enter", "enviar", "clique_caixa"))

    def mensagem(self, cid, body, from_me=True, ack=1, t=None):
        self._seq += 1
        self.chats[cid]["msgs"].append({"id": f"{'true' if from_me else 'false'}_{cid}_M{self._seq}", "fromMe": from_me,
                                        "t": t if t is not None else int(dt.datetime.now().timestamp()), "acks": [ack], "body": body})

    # ---------- caixa e teclado
    def caixa(self):
        return self.chats[self.ativo]["rascunho"] if self.ativo in self.chats else []

    def tecla(self, k):
        self.acoes["teclado"] += 1
        if k == "Control+A":
            self._sel = True
        elif k == "Backspace" and self._sel:
            self.acoes["limpar"] += 1
            self.chats[self.ativo]["rascunho"] = []
            self._sel = False
        elif k == "Shift+Enter":
            self.chats[self.ativo]["rascunho"].append("")
        elif k == "Enter":
            self.acoes["enter"] += 1
            r = self.chats[self.ativo]["rascunho"]
            if self.enter_envia and r:
                self._seq += 1
                self.chats[self.ativo]["msgs"].append({"id": f"true_{self.ativo}_N{self._seq}", "fromMe": True,
                                                       "t": int(dt.datetime.now().timestamp()), "acks": list(self.acks),
                                                       "body": (self.ajuste_corpo or (lambda b: b))("\n".join(r))})
                self.chats[self.ativo]["rascunho"] = []

    def inserir(self, txt):
        self.acoes["teclado"] += 1
        self.acoes["digitar"] += 1
        r = self.chats[self.ativo]["rascunho"]
        if not r:
            r.append("")
        r[-1] += txt


class PaginaFalsa:
    url = "https://web.whatsapp.com/"

    def __init__(self, aba: AbaFalsa):
        self.aba = aba
        aba_ = aba

        class Teclado:
            def press(self, k):
                aba_.tecla(k)

            def insert_text(self, t):
                aba_.inserir(t)

        self.keyboard = Teclado()

    def evaluate(self, js, arg=None):
        if arg is None:
            return True   # wa-js ja carregada
        return self.aba.js(arg)

    def wait_for_selector(self, *_a, **_k):
        if not self.aba.composer_visivel:
            raise TimeoutError("caixa nao apareceu (simulado)")

    def wait_for_timeout(self, *_a):
        return None

    def locator(self, sel):
        aba = self.aba

        class Loc:
            first = None

            def click(self):
                aba.acoes["clique_caixa"] += 1

            def locator(self, _s):
                return self

            def all_inner_texts(self):
                return [linha for linha in aba.caixa() if linha.strip()]

        loc = Loc()
        loc.first = loc
        assert sel == getattr(rr, "COMPOSER", sel), f"seletor inesperado: {sel}"   # a busca e a lateral nunca sao tocadas
        return loc


def playwright_falso(pagina):
    class Br:
        contexts = [type("Ctx", (), {"pages": [pagina] if pagina else []})()]

    @contextlib.contextmanager
    def fabrica():
        yield type("P", (), {"chromium": type("Ch", (), {"connect_over_cdp": staticmethod(lambda _u, **_k: Br())})()})()

    return fabrica


def aba_padrao(titulo_proprio="@josemar_ficticio"):
    """Chat proprio com titulo diferente do configurado (a hipotese da S01) e um homonimo com o titulo configurado."""
    return (AbaFalsa().chat(LID, titulo_proprio, t=200)
            .chat("551191111222@c.us", TELEFONE_CFG, t=300)          # homonimo: titulo igual ao configurado, outra pessoa
            .chat("1203630@g.us", "Homonimo Ficticio", t=250))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        cfg = Path(self._tmp.name) / "config.json"
        cfg.write_text(json.dumps({"chat_title": TELEFONE_CFG}), encoding="utf-8")
        for p in (mock.patch.dict(os.environ, {"CENTRAL_COMPRAS_DADOS_PRIVADOS": self._tmp.name}),
                  mock.patch.object(rr, "CONFIG_PATH", cfg),
                  mock.patch.object(rr, "ZAP_POSSE_PY", Path(self._tmp.name) / "sem-posse.py"),
                  mock.patch.object(rr, "ZAP_VIVO_JS", Path(self._tmp.name) / "sem-zap-vivo.mjs"),
                  mock.patch.object(rr, "ESPERA_CONFIRMACAO_S", 0.05),
                  mock.patch.object(rr.time, "sleep", lambda *_: None)):
            p.start()
            self.addCleanup(p.stop)
        # Posse da aba SIMULADA explicitamente (S02-R1: sem o auxiliar de posse o envio nao toca na aba).
        self._p_pegar = mock.patch.object(rr, "_adquirir_posse_zap", return_value=(True, "posse simulada"))
        self._p_soltar = mock.patch.object(rr, "_soltar_posse_zap")
        self.posse_pegar = self._p_pegar.start()
        self.posse_soltar = self._p_soltar.start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self._tmp.cleanup)

    def enviar(self, aba, texto="CORPO_SINTETICO linha 1\n*negrito* linha 2", **kw):
        with mock.patch.object(rr, "sync_playwright", playwright_falso(PaginaFalsa(aba) if aba else None)):
            return rr.enviar_whatsapp(texto, **kw)

    def assert_privado(self, *textos):
        for t in textos:
            for m in MARCADORES_PROIBIDOS:
                self.assertNotIn(m, str(t))

    def diario(self):
        arq = Path(self._tmp.name) / "radar" / envio.ARQ_DIARIO
        return arq.read_text(encoding="utf-8") if arq.exists() else ""

    def saidas(self, aba, cid):
        return [m for m in aba.chats[cid]["msgs"] if m["fromMe"]]


class DestinoTest(Base):
    def test_c4_titulo_diferente_com_identidade_verificavel_confirma_sem_tocar_na_busca(self):
        aba = aba_padrao()
        ok, info = self.enviar(aba)
        self.assertTrue(ok, info)
        self.assertEqual(envio.codigo(info), envio.CONFIRMADO)
        self.assertEqual(len(self.saidas(aba, LID)), 1)
        self.assertEqual(aba.disparos(), 1)
        self.assertEqual(aba.acoes["teclado"], 0, "S02-R1: nenhum teclado global")
        self.assertEqual(aba.busca, "busca anterior do usuario", "a busca nao pode ser alterada")
        self.assert_privado(info, self.diario())

    def test_homonimo_com_titulo_configurado_nunca_recebe(self):
        aba = aba_padrao()
        ok, _ = self.enviar(aba)
        self.assertTrue(ok)
        self.assertEqual(self.saidas(aba, "551191111222@c.us"), [])
        self.assertEqual(self.saidas(aba, "1203630@g.us"), [])

    def test_chat_proprio_pelo_telefone_tambem_vale(self):
        aba = AbaFalsa().chat(CONTA, "Voce", t=10)
        ok, info = self.enviar(aba)
        self.assertTrue(ok, info)
        self.assertEqual(len(self.saidas(aba, CONTA)), 1)

    def test_conta_logada_diferente_da_esperada_nao_escreve(self):
        aba = aba_padrao()
        aba.conta = "551193333444@c.us"
        ok, info = self.enviar(aba)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info.split(" (apos")[0]), envio.DESTINO_AMBIGUO)
        self.assertEqual(aba.escritas(), 0)
        self.assert_privado(info)

    def test_sem_conta_esperada_configurada_nao_usa_a_conta_logada(self):
        aba = aba_padrao()
        (Path(self._tmp.name) / "config.json").write_text("{}", encoding="utf-8")
        ok, info = self.enviar(aba)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.DESTINO_AUSENTE)
        self.assertEqual(aba.escritas(), 0)

    def test_chat_proprio_inexistente(self):
        aba = AbaFalsa().chat("551191111222@c.us", TELEFONE_CFG)
        ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.DESTINO_AUSENTE)
        self.assertEqual(aba.escritas(), 0)

    def test_abertura_cai_em_outra_conversa(self):
        """S02: abrir caia em outra conversa e o envio desistia. S02-R1: o envio nao depende de abrir nem do foco; com a
        conversa ativa em outro chat o disparo vai ao id do chat proprio e a outra conversa fica intocada."""
        aba = aba_padrao()
        aba.js_original = aba.js

        def abrir_errado(a):
            if a["op"] == "abrir":
                aba.ativo = "551191111222@c.us"
                return aba.ativo
            return aba.js_original(a)

        aba.js = abrir_errado
        aba.ativo = "551191111222@c.us"
        ok, info = self.enviar(aba)
        self.assertEqual(self.saidas(aba, "551191111222@c.us"), [])
        self.assertEqual(aba.chats["551191111222@c.us"]["rascunho"], [])
        self.assertTrue(ok, info)
        self.assertEqual(len(self.saidas(aba, LID)), 1)


class SessaoEPosseTest(Base):
    def test_sem_aba_do_whatsapp(self):
        ok, info = self.enviar(None, tentativas=3)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.SESSAO)

    def test_wajs_nao_pronta_repete_e_nao_digita(self):
        aba = aba_padrao()
        aba.pronto = False
        with mock.patch.object(rr.PortaPlaywright, "preparar", return_value=False):
            ok, info = self.enviar(aba, tentativas=3)
        self.assertEqual(envio.codigo(info), envio.SESSAO)
        self.assertIn("apos 3 tentativa", info)
        self.assertEqual(aba.escritas(), 0)

    def test_c3_tempo_esgotado_no_zap_vivo(self):
        import subprocess

        def estoura(*a, **k):
            raise subprocess.TimeoutExpired("node", 90)

        aba = aba_padrao()
        with mock.patch.object(rr, "ZAP_VIVO_JS", Path(__file__)), mock.patch.object(rr.subprocess, "run", side_effect=estoura):
            ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.TEMPO)
        self.assertEqual(sum(aba.acoes.values()), 0)

    def test_zap_vivo_com_codigo_de_erro(self):
        import subprocess
        aba = aba_padrao()
        with mock.patch.object(rr, "ZAP_VIVO_JS", Path(__file__)), \
                mock.patch.object(rr.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.SESSAO)
        self.assertEqual(sum(aba.acoes.values()), 0)

    def test_posse_ocupada_nao_toca_na_aba_e_nao_solta_posse_alheia(self):
        aba = aba_padrao()
        with mock.patch.object(rr, "_adquirir_posse_zap", return_value=(False, "RECUSADO: ocupado")), \
                mock.patch.object(rr, "_soltar_posse_zap") as soltar:
            ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.POSSE)
        self.assertIn("RECUSADO", info)
        soltar.assert_not_called()
        self.assertEqual(sum(aba.acoes.values()), 0)

    def test_trava_ocupada(self):
        aba = aba_padrao()
        with mock.patch.object(rr.trava, "aguardar", side_effect=rr.trava.TravaOcupada("x")):
            ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.POSSE)
        self.assertEqual(sum(aba.acoes.values()), 0)

    def test_posse_e_solta_em_toda_saida_inclusive_erro_inesperado(self):
        aba = aba_padrao()
        with mock.patch.object(rr, "_adquirir_posse_zap", return_value=(True, "ok")), \
                mock.patch.object(rr, "_soltar_posse_zap") as soltar, \
                mock.patch.object(rr, "_enviar_com_retentativas", side_effect=RuntimeError("boom")):
            ok, info = self.enviar(aba)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.ANTES_ENTER)
        soltar.assert_called_once()


class AntesDoEnterTest(Base):
    """S02: rascunho, troca de chat e edicao da caixa faziam o envio desistir (e a troca podia escapar, achado A do Codex).
    S02-R1: o disparo e amarrado ao id do chat proprio e nao usa caixa nem teclado; o que esta na tela fica intocado e o
    destino e o conteudo nao mudam."""

    def test_rascunho_preexistente_e_preservado(self):
        aba = aba_padrao()
        aba.chats[LID]["rascunho"] = ["rascunho do Josemar"]
        ok, info = self.enviar(aba)
        self.assertTrue(ok, info)
        self.assertEqual(aba.chats[LID]["rascunho"], ["rascunho do Josemar"], "rascunho nunca e substituido nem apagado")
        self.assertEqual((aba.acoes["teclado"], aba.acoes["limpar"]), (0, 0))
        self.assertEqual([m["body"] for m in self.saidas(aba, LID)], ["CORPO_SINTETICO linha 1\n*negrito* linha 2"])

    def test_troca_de_chat_depois_de_digitar(self):
        aba = aba_padrao()
        aba.chats["551191111222@c.us"]["rascunho"] = ["rascunho de outra conversa"]

        def troca(a):
            a.ativo = "551191111222@c.us"

        aba.gancho_pre_enter = troca
        aba.ganchos["enviar"] = troca
        ok, info = self.enviar(aba, tentativas=1)
        self.assertEqual(aba.chats["551191111222@c.us"]["rascunho"], ["rascunho de outra conversa"], "nunca mexe na caixa de outra conversa")
        self.assertEqual(self.saidas(aba, "551191111222@c.us"), [], "nada sai na outra conversa")
        self.assertEqual(aba.acoes["teclado"], 0)
        self.assertTrue(ok, info)
        self.assertEqual(len(self.saidas(aba, LID)), 1)

    def test_texto_mudou_antes_do_enter(self):
        aba = aba_padrao()

        def edita(a):
            a.chats[LID]["rascunho"].append("linha que alguem digitou")

        aba.gancho_pre_enter = edita
        aba.ganchos["enviar"] = edita
        ok, info = self.enviar(aba, tentativas=1)
        self.assertIn("linha que alguem digitou", aba.chats[LID]["rascunho"], "conteudo alheio nao e apagado")
        self.assertTrue(ok, info)
        self.assertNotIn("linha que alguem digitou", self.saidas(aba, LID)[0]["body"], "o texto enviado e so o nosso")

    def test_caixa_de_texto_indisponivel_nao_e_usada(self):
        aba = aba_padrao()
        aba.composer_visivel = False
        ok, info = self.enviar(aba, tentativas=3)
        self.assertTrue(ok, info)
        self.assertEqual(aba.acoes["teclado"] + aba.acoes["clique_caixa"], 0)


class DepoisDoEnterTest(Base):
    def test_sucesso_realista_espera_aceite_do_servico(self):
        aba = aba_padrao()
        aba.acks = [0, 0, 2]
        ok, info = self.enviar(aba)
        self.assertTrue(ok, info)
        self.assertIn("entregue", info)
        self.assertIn('"estado": "confirmado"', self.diario())

    def test_mensagem_so_no_aparelho_e_incerta(self):
        aba = aba_padrao()
        aba.acks = [0]
        ok, info = self.enviar(aba)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertEqual(aba.disparos(), 1)

    def test_c1_enter_sem_efeito_nao_e_sucesso_e_nao_repete(self):
        aba = aba_padrao()
        aba.enter_envia = False
        ok, info = self.enviar(aba, tentativas=3)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertEqual(aba.disparos(), 1)
        self.assertEqual(aba.chats[LID]["rascunho"], [], "nada fica na caixa do chat proprio")

    def test_c2_excecao_depois_do_enter_nao_duplica(self):
        aba = aba_padrao()
        aba.falha_ao_ler_depois_do_enter = True
        ok, info = self.enviar(aba, tentativas=3)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertEqual(aba.disparos(), 1)
        self.assertEqual(len(self.saidas(aba, LID)), 1)

    def test_corpo_com_espacos_ajustados_confirma_e_texto_diferente_nao(self):
        aba = aba_padrao()
        aba.ajuste_corpo = lambda b: "  " + b.replace("\n", " \n\n") + " "
        self.assertTrue(self.enviar(aba)[0])
        aba2 = aba_padrao()
        aba2.ajuste_corpo = lambda b: b.replace("linha 2", "linha 3")
        ok, info = self.enviar(aba2, "CORPO_SINTETICO outro relatorio\nlinha 2")
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertIn("nao confere com o texto", info)

    def test_mensagem_antiga_igual_nao_conta_como_confirmacao(self):
        aba = aba_padrao()
        texto = "CORPO_SINTETICO repetido"
        aba.mensagem(LID, texto, ack=3)      # ja estava no chat antes do Enter
        aba.enter_envia = False
        ok, info = self.enviar(aba, texto)
        # S02-R4 (decisao do Josemar: ler o chat antes de disparar): o texto igual ja esta no chat, entao nada e disparado. A
        # mensagem antiga continua sem servir de prova de um disparo novo: nao ha disparo novo e o resultado nao e confirmado.
        # (A aba falsa gera ids curtos, fora do formato real: o canal nao aceita a mensagem como prova e devolve [duplicado]. Com id
        # no formato real e sem outra entrega que a reivindique, a mensagem vira a prova desta entrega: LeituraPreviaTest, R4.)
        self.assertFalse(ok, info)
        self.assertEqual((envio.codigo(info), aba.disparos()), (envio.DUPLICADO, 0))

    def test_ultima_mensagem_de_outra_pessoa_nao_confirma(self):
        aba = aba_padrao()
        aba.enter_envia = False
        aba.mensagem(LID, "CORPO_SINTETICO linha 1\n*negrito* linha 2", from_me=False)
        ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.INCERTO)


class RetomadaTest(Base):
    def test_reinicio_depois_do_enter_reconcilia_sem_apertar_de_novo(self):
        """S02-R1: a reconciliacao procura a mensagem com o id registrado ANTES do disparo (nao texto parecido)."""
        texto = "CORPO_SINTETICO da fila"
        aba = aba_padrao()
        aba.mensagem(LID, texto, ack=2)                       # o processo morreu depois do disparo; a mensagem saiu
        msg_id = aba.chats[LID]["msgs"][-1]["id"]
        with envio.chave("outbox:7"):
            envio.marcar("outbox:7", "tentativa", msg=msg_id.rsplit("_", 1)[1], alvo_h=envio.hash_id(LID),
                         hash_texto=envio.hash_texto(texto))
            ok, info = self.enviar(aba, texto)
        self.assertTrue(ok, info)
        self.assertIn("reconciliado", info)
        self.assertEqual(aba.disparos(), 0)
        self.assertEqual(len(self.saidas(aba, LID)), 1)

    def test_reinicio_sem_prova_fica_incerto_e_nao_repete(self):
        texto = "CORPO_SINTETICO da fila"
        aba = aba_padrao()
        with envio.chave("outbox:8"):
            envio.marcar("outbox:8", "enter", hash_texto=envio.hash_texto(texto))
            ok, info = self.enviar(aba, texto)
            ok2, info2 = self.enviar(aba, texto)
        self.assertEqual((envio.codigo(info), envio.codigo(info2)), (envio.INCERTO, envio.INCERTO))
        self.assertEqual(aba.escritas(), 0)

    def test_fila_retomada_apos_reinicio_entre_tentativa_e_registro(self):
        """Processo morreu depois do Enter do item da fila e antes de marcar o item: a drenagem seguinte reconcilia."""
        con = db.abrir()
        oid = outbox.enfileirar(con, "CORPO_SINTETICO relatorio", "rastreador-ares", "[tempo_esgotado] x")
        row = con.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
        texto_fila = f"📬 *Reenvio* (a mensagem das {str(row['criado_em'])[11:16]} nao tinha saido na hora)\n\nCORPO_SINTETICO relatorio"
        aba = aba_padrao()
        aba.mensagem(LID, texto_fila, ack=1)
        envio.marcar(f"outbox:{oid}", "tentativa", msg=aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1],
                     alvo_h=envio.hash_id(LID), hash_texto=envio.hash_texto(texto_fila))
        with mock.patch.object(rr, "sync_playwright", playwright_falso(PaginaFalsa(aba))), mock.patch("builtins.print"):
            res = outbox.drenar(con, rr.enviar_whatsapp)
        self.assertTrue(res[0][1], res)
        self.assertEqual(con.execute("SELECT desfecho FROM outbox WHERE id=?", (oid,)).fetchone()[0], "enviado")
        self.assertEqual(aba.disparos(), 0)
        con.close()

    def test_incerto_sai_da_fila_e_nao_e_reenviado(self):
        aba = aba_padrao()
        aba.enter_envia = False
        estado = Path(self._tmp.name) / "estado.json"
        hist = Path(self._tmp.name) / "hist.jsonl"
        with mock.patch.object(rr, "sync_playwright", playwright_falso(PaginaFalsa(aba))), mock.patch("builtins.print"), \
                contextlib.redirect_stderr(io.StringIO()):
            ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                 montar_mensagem=lambda *a, **k: "CORPO_SINTETICO relatorio", estado_path=estado, hist_path=hist,
                                 enviar_zap=True, enviar_fn=rr.enviar_whatsapp, persistir=False, pausa_retentativa_s=-1)
            con = db.abrir()
            self.assertEqual(outbox.drenar(con, rr.enviar_whatsapp), [])
        itens = con.execute("SELECT desfecho FROM outbox").fetchall()
        con.close()
        self.assertEqual([r[0] for r in itens], [envio.DESFECHO_INCERTO])
        self.assertEqual(aba.disparos(), 1, "um disparo no total: nem o laco nem a fila repetiram")

    def test_mesma_chave_confirmada_nao_reenvia(self):
        aba = aba_padrao()
        with envio.chave("relatorio:x"):
            self.assertTrue(self.enviar(aba)[0])
            ok, info = self.enviar(aba)
        self.assertTrue(ok)
        self.assertIn("ja confirmado", info)
        self.assertEqual(aba.disparos(), 1)


class ContratoTest(Base):
    def test_codigos_e_tupla(self):
        self.assertEqual(envio.resultado(envio.CONFIRMADO, "x"), (True, "[confirmado] x"))
        self.assertEqual(envio.resultado(envio.INCERTO, "x")[0], False)
        self.assertIsNone(envio.codigo("texto livre"))
        self.assertTrue(envio.ANTES_DO_ENTER.isdisjoint({envio.INCERTO, envio.CONFIRMADO}))

    def test_chamar_nunca_levanta_e_usa_o_diario_para_classificar(self):
        def quebra(_t):
            raise TimeoutError("x")
        ok, info = envio.chamar(quebra, "a", "k1")
        self.assertEqual(envio.codigo(info), envio.TEMPO)

        def quebra_depois_do_enter(_t):
            envio.marcar("k2", "enter", hash_texto="h")
            raise RuntimeError("x")
        ok, info = envio.chamar(quebra_depois_do_enter, "a", "k2")
        self.assertEqual(envio.codigo(info), envio.INCERTO)

    def test_enfileirar_incerto_nao_fica_pendente(self):
        con = db.abrir()
        outbox.enfileirar(con, "x", "o", "[incerto] y")
        outbox.enfileirar(con, "x", "o", "[tempo_esgotado] y")
        self.assertEqual(len(outbox.pendentes(con, 10)), 1)
        con.close()

    def test_motivos_e_diario_sem_dado_pessoal(self):
        infos = []
        for prep in (lambda a: None, lambda a: setattr(a, "enter_envia", False), lambda a: setattr(a, "conta", "551193333444@c.us"),
                     lambda a: a.chats[LID]["rascunho"].append("x")):
            aba = aba_padrao()
            prep(aba)
            infos.append(self.enviar(aba)[1])
        self.assert_privado(*infos, self.diario())


if __name__ == "__main__":
    unittest.main()
