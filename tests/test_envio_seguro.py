"""S02: entrega segura no WhatsApp com transporte e pagina SIMULADOS.

A aba falsa responde as mesmas operacoes que a PortaPlaywright pede (wa-js por `evaluate`, caixa de texto e teclado), entao o
codigo real de rastrear_robos_bf roda de ponta a ponta sem navegador. Telefone, ids e titulos sao ficticios. Sem WhatsApp real.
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
        self._sel = False
        self._seq = 0

    def chat(self, cid, titulo, t=100, rascunho=None):
        self.chats[cid] = {"titulo": titulo, "t": t, "msgs": [], "rascunho": list(rascunho or [])}
        return self

    # ---------- wa-js
    def js(self, a):
        op = a["op"]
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
        raise AssertionError(op)

    def mensagem(self, cid, body, from_me=True, ack=1, t=None):
        self._seq += 1
        self.chats[cid]["msgs"].append({"id": f"{'true' if from_me else 'false'}_{cid}_M{self._seq}", "fromMe": from_me,
                                        "t": t if t is not None else int(dt.datetime.now().timestamp()), "acks": [ack], "body": body})

    # ---------- caixa e teclado
    def caixa(self):
        return self.chats[self.ativo]["rascunho"] if self.ativo in self.chats else []

    def tecla(self, k):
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
        assert sel == rr.COMPOSER, f"seletor inesperado: {sel}"   # a busca e a lateral nunca sao tocadas
        return loc


def playwright_falso(pagina):
    class Br:
        contexts = [type("Ctx", (), {"pages": [pagina] if pagina else []})()]

    @contextlib.contextmanager
    def fabrica():
        yield type("P", (), {"chromium": type("Ch", (), {"connect_over_cdp": staticmethod(lambda _u: Br())})()})()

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
        self.assertEqual(aba.acoes["enter"], 1)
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
        self.assertEqual((aba.acoes["abrir"], aba.acoes["digitar"], aba.acoes["enter"]), (0, 0, 0))
        self.assert_privado(info)

    def test_sem_conta_esperada_configurada_nao_usa_a_conta_logada(self):
        aba = aba_padrao()
        (Path(self._tmp.name) / "config.json").write_text("{}", encoding="utf-8")
        ok, info = self.enviar(aba)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.DESTINO_AUSENTE)
        self.assertEqual(aba.acoes["digitar"] + aba.acoes["enter"], 0)

    def test_chat_proprio_inexistente(self):
        aba = AbaFalsa().chat("551191111222@c.us", TELEFONE_CFG)
        ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.DESTINO_AUSENTE)
        self.assertEqual(aba.acoes["enter"], 0)

    def test_abertura_cai_em_outra_conversa(self):
        aba = aba_padrao()
        aba.js_original = aba.js

        def abrir_errado(a):
            if a["op"] == "abrir":
                aba.ativo = "551191111222@c.us"
                return aba.ativo
            return aba.js_original(a)

        aba.js = abrir_errado
        ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.DESTINO_AMBIGUO)
        self.assertEqual(aba.acoes["digitar"] + aba.acoes["enter"], 0)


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
        self.assertEqual(aba.acoes["digitar"], 0)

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
    def test_rascunho_preexistente_e_preservado(self):
        aba = aba_padrao()
        aba.chats[LID]["rascunho"] = ["rascunho do Josemar"]
        ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.ANTES_ENTER)
        self.assertEqual(aba.chats[LID]["rascunho"], ["rascunho do Josemar"])
        self.assertEqual((aba.acoes["digitar"], aba.acoes["limpar"], aba.acoes["enter"]), (0, 0, 0))
        self.assertIn("tentativa(s)", info)
        self.assertIn("apos 1 tentativa", info, "rascunho nao e repetido")

    def test_troca_de_chat_depois_de_digitar(self):
        aba = aba_padrao()
        aba.chats["551191111222@c.us"]["rascunho"] = ["rascunho de outra conversa"]

        def troca(a):
            a.ativo = "551191111222@c.us"

        aba.gancho_pre_enter = troca
        ok, info = self.enviar(aba, tentativas=1)
        self.assertEqual(envio.codigo(info), envio.ANTES_ENTER)
        self.assertIn("conversa mudou antes do Enter", info)
        self.assertEqual(aba.acoes["enter"], 0)
        self.assertEqual(aba.chats["551191111222@c.us"]["rascunho"], ["rascunho de outra conversa"], "nunca apaga a caixa de outra conversa")
        self.assertEqual(aba.chats[LID]["rascunho"], [], "o texto digitado sai da caixa do chat proprio")
        self.assertEqual(self.saidas(aba, "551191111222@c.us"), [])

    def test_texto_mudou_antes_do_enter(self):
        aba = aba_padrao()

        def edita(a):
            a.chats[LID]["rascunho"].append("linha que alguem digitou")

        aba.gancho_pre_enter = edita
        ok, info = self.enviar(aba, tentativas=1)
        self.assertEqual(envio.codigo(info), envio.ANTES_ENTER)
        self.assertEqual(aba.acoes["enter"], 0)
        self.assertIn("linha que alguem digitou", aba.chats[LID]["rascunho"], "conteudo alheio nao e apagado")

    def test_caixa_nao_fica_pronta_repete_sem_enter(self):
        aba = aba_padrao()
        aba.composer_visivel = False
        ok, info = self.enviar(aba, tentativas=3)
        self.assertEqual(envio.codigo(info), envio.ANTES_ENTER)
        self.assertIn("apos 3 tentativa", info)
        self.assertEqual(aba.acoes["enter"], 0)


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
        self.assertEqual(aba.acoes["enter"], 1)

    def test_c1_enter_sem_efeito_nao_e_sucesso_e_nao_repete(self):
        aba = aba_padrao()
        aba.enter_envia = False
        ok, info = self.enviar(aba, tentativas=3)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertEqual(aba.acoes["enter"], 1)
        self.assertEqual(aba.chats[LID]["rascunho"], [], "o texto que sobrou na caixa e retirado")

    def test_c2_excecao_depois_do_enter_nao_duplica(self):
        aba = aba_padrao()
        aba.falha_ao_ler_depois_do_enter = True
        ok, info = self.enviar(aba, tentativas=3)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertEqual(aba.acoes["enter"], 1)
        self.assertEqual(len(self.saidas(aba, LID)), 1)

    def test_corpo_com_espacos_ajustados_confirma_e_texto_diferente_nao(self):
        aba = aba_padrao()
        aba.ajuste_corpo = lambda b: "  " + b.replace("\n", " \n\n") + " "
        self.assertTrue(self.enviar(aba)[0])
        aba2 = aba_padrao()
        aba2.ajuste_corpo = lambda b: b.replace("linha 2", "linha 3")
        ok, info = self.enviar(aba2, "CORPO_SINTETICO outro relatorio\nlinha 2")
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertIn("texto diferente", info)

    def test_mensagem_antiga_igual_nao_conta_como_confirmacao(self):
        aba = aba_padrao()
        texto = "CORPO_SINTETICO repetido"
        aba.mensagem(LID, texto, ack=3)      # ja estava no chat antes do Enter
        aba.enter_envia = False
        ok, info = self.enviar(aba, texto)
        self.assertEqual(envio.codigo(info), envio.INCERTO)

    def test_ultima_mensagem_de_outra_pessoa_nao_confirma(self):
        aba = aba_padrao()
        aba.enter_envia = False
        aba.mensagem(LID, "CORPO_SINTETICO linha 1\n*negrito* linha 2", from_me=False)
        ok, info = self.enviar(aba)
        self.assertEqual(envio.codigo(info), envio.INCERTO)


class RetomadaTest(Base):
    def test_reinicio_depois_do_enter_reconcilia_sem_apertar_de_novo(self):
        texto = "CORPO_SINTETICO da fila"
        aba = aba_padrao()
        aba.mensagem(LID, texto, ack=2)                       # o processo morreu depois do Enter; a mensagem saiu
        with envio.chave("outbox:7"):
            envio.marcar("outbox:7", "enter", hash_texto=envio.hash_texto(texto))
            ok, info = self.enviar(aba, texto)
        self.assertTrue(ok, info)
        self.assertIn("reconciliado", info)
        self.assertEqual(aba.acoes["enter"], 0)
        self.assertEqual(len(self.saidas(aba, LID)), 1)

    def test_reinicio_sem_prova_fica_incerto_e_nao_repete(self):
        texto = "CORPO_SINTETICO da fila"
        aba = aba_padrao()
        with envio.chave("outbox:8"):
            envio.marcar("outbox:8", "enter", hash_texto=envio.hash_texto(texto))
            ok, info = self.enviar(aba, texto)
            ok2, info2 = self.enviar(aba, texto)
        self.assertEqual((envio.codigo(info), envio.codigo(info2)), (envio.INCERTO, envio.INCERTO))
        self.assertEqual(aba.acoes["enter"] + aba.acoes["digitar"], 0)

    def test_fila_retomada_apos_reinicio_entre_tentativa_e_registro(self):
        """Processo morreu depois do Enter do item da fila e antes de marcar o item: a drenagem seguinte reconcilia."""
        con = db.abrir()
        oid = outbox.enfileirar(con, "CORPO_SINTETICO relatorio", "rastreador-ares", "[tempo_esgotado] x")
        row = con.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
        texto_fila = f"📬 *Reenvio* (a mensagem das {str(row['criado_em'])[11:16]} nao tinha saido na hora)\n\nCORPO_SINTETICO relatorio"
        aba = aba_padrao()
        aba.mensagem(LID, texto_fila, ack=1)
        envio.marcar(f"outbox:{oid}", "enter", hash_texto=envio.hash_texto(texto_fila))
        with mock.patch.object(rr, "sync_playwright", playwright_falso(PaginaFalsa(aba))), mock.patch("builtins.print"):
            res = outbox.drenar(con, rr.enviar_whatsapp)
        self.assertTrue(res[0][1], res)
        self.assertEqual(con.execute("SELECT desfecho FROM outbox WHERE id=?", (oid,)).fetchone()[0], "enviado")
        self.assertEqual(aba.acoes["enter"], 0)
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
        self.assertEqual(aba.acoes["enter"], 1, "um Enter no total: nem o laco nem a fila repetiram")

    def test_mesma_chave_confirmada_nao_reenvia(self):
        aba = aba_padrao()
        with envio.chave("relatorio:x"):
            self.assertTrue(self.enviar(aba)[0])
            ok, info = self.enviar(aba)
        self.assertTrue(ok)
        self.assertIn("ja confirmado", info)
        self.assertEqual(aba.acoes["enter"], 1)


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
