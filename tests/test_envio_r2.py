"""S02-R2: reproducao de cada linha do parecer do Codex sobre a S02-R1 (5e1abcf) e do roteiro, antes e depois da correcao.

Tudo simulado: pagina, transporte, posse, relogio e banco em pasta temporaria. Telefone, ids e textos sao ficticios. Sem
WhatsApp, CDP ou auxiliar real. Rodados contra 5e1abcf, os testes das falhas demonstradas falham; contra a S02-R2, passam.
As falhas aqui sao INJETADAS (retornos invalidos, interrupcoes); nenhuma foi vista na operacao. A unica recusa observada na
operacao e a do id de mensagem invalido (FormatoDoIdTest), cuja causa real continua sem confirmacao.
"""

import contextlib
import datetime as dt
import gc
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radar import ativacao, ciclo, db, envio, outbox, varredura
from scripts import rastrear_robos_bf as rr
from tests.test_envio_seguro import CONTA, LID, AbaFalsa, Base, PaginaFalsa, aba_padrao, playwright_falso

AGORA = dt.datetime(2026, 12, 13, 10, 0)
OUTRA_CONTA = "551193333444@c.us"
TERCEIRO = "551191111222@c.us"


class Morte(BaseException):
    """Processo encerrado no meio (nada captura)."""


def _marcar_incerto(chave, msg, texto, alvo=LID, **extra):
    envio.marcar(chave, "incerto", msg=msg, alvo_h=envio.hash_id(alvo), hash_texto=envio.hash_texto(texto), **extra)


def _enfileirar(con, texto, erro, entrega=None, **kw):
    """Enfileira com a identidade da entrega; no codigo anterior (sem o parametro) enfileira como ele fazia."""
    try:
        return outbox.enfileirar(con, texto, kw.pop("origem", "rastreador-ares"), erro, entrega=entrega, **kw)
    except TypeError:
        return outbox.enfileirar(con, texto, "rastreador-ares", erro, **kw)


class R2(Base):
    def setUp(self):
        super().setUp()
        self.silencio = [mock.patch("builtins.print"), contextlib.redirect_stderr(io.StringIO())]
        for c in self.silencio:
            c.__enter__()
            self.addCleanup(c.__exit__, None, None, None)

    @contextlib.contextmanager
    def canal(self, aba):
        with mock.patch.object(rr, "sync_playwright", playwright_falso(PaginaFalsa(aba))):
            yield

    def banco(self):
        con = db.abrir()
        self.addCleanup(con.close)
        return con

    def linhas(self, con):
        return [dict(r) for r in con.execute("SELECT * FROM outbox ORDER BY id")]


# ============================================================================ 1. formato do id (unica recusa observada)
class FormatoDoIdTest(R2):
    def test_id_do_chat_consigo_mesmo_com_sufixo_out_confirma(self):
        """wa-js 4.8.5 gera a chave com selfDir 'out'. Se o WhatsApp serializar isso como sufixo, o codigo anterior recusava."""
        aba = aba_padrao()
        aba.sufixo_id = "_out"
        ok, info = self.enviar(aba)
        self.assertTrue(ok, info)
        self.assertEqual(aba.disparos(), 1)
        self.assertTrue(envio.situacao(envio.chave_atual("CORPO_SINTETICO linha 1\n*negrito* linha 2"))["msg"].endswith("_out"))

    def test_reconciliacao_de_id_com_sufixo_out(self):
        aba = aba_padrao()
        aba.sufixo_id, aba.acks = "_out", [0]
        with envio.chave("outbox:1"):
            r1 = self.enviar(aba)
            aba.chats[LID]["msgs"][-1]["acks"] = [2]
            r2 = self.enviar(aba)
        self.assertEqual((envio.codigo(r1[1]), r2[0], aba.disparos()), (envio.INCERTO, True, 1), (r1, r2))

    def test_divergencias_nao_disparam_e_registram_so_a_classe(self):
        casos = {
            "direcao_recebida": f"false_{LID}_3EB0AAAAAAAA",
            "chat_divergente": f"true_{TERCEIRO}_3EB0AAAAAAAA",
            "sufixo_in": f"true_{LID}_3EB0AAAAAAAA_in",
            "com_participante": f"true_{LID}_3EB0AAAAAAAA_{CONTA}",
            "com_out_e_participante": f"true_{LID}_3EB0AAAAAAAA_out_{CONTA}",
            "token_curto": f"true_{LID}_AB",
            "vazio": "",
            "nao_texto": {"_serialized": "x"},
        }
        for nome, valor in casos.items():
            with self.subTest(nome):
                aba = aba_padrao()
                js = aba.js
                aba.js = lambda a, _js=js, _v=valor: _v if a["op"] == "gerar_id" else _js(a)
                ok, info = self.enviar(aba, f"CORPO_SINTETICO {nome}", tentativas=1)
                self.assertFalse(ok, info)
                self.assertEqual(envio.codigo(info), envio.ANTES_ENTER)
                self.assertEqual(aba.disparos(), 0)
                self.assert_privado(info)
                self.assertNotIn("3EB0", info, "o motivo nunca leva o id")
                self.assertRegex(info, r"classe: [a-z_]+", "o motivo leva a classe segura da recusa")


# ============================================================================ 2. respostas, prova de identidade, aba, posse
class RespostaDoDisparoTest(R2):
    TEXTO = "CORPO_SINTETICO resposta"

    def _com_resposta(self, fabrica):
        aba = aba_padrao()
        original = aba._enviar

        def responde(a):
            original(a)                       # dispara de verdade (simulado) e so depois devolve a resposta injetada
            return fabrica(a)

        aba._enviar = responde
        return aba

    def test_resposta_invalida_depois_do_registro_fica_incerta_e_nao_repete(self):
        casos = {
            "nula": lambda a: None,
            "vazia": lambda a: {},
            "lista": lambda a: [True],
            "recusa_sem_motivo": lambda a: {"enviado": False},
            "motivo_desconhecido": lambda a: {"enviado": False, "motivo": "DETALHE_LIVRE_550090000000"},
            "motivo_nao_texto": lambda a: {"enviado": False, "motivo": ["conta"]},
            "enviado_sem_id": lambda a: {"enviado": True},
            "enviado_outro_id": lambda a: {"enviado": True, "id": a["msg_id"] + "X"},
            "enviado_nao_booleano": lambda a: {"enviado": "false", "id": a["msg_id"]},
            "contraditoria": lambda a: {"enviado": True, "id": a["msg_id"], "motivo": "conta"},
            "recusa_com_id": lambda a: {"enviado": False, "motivo": "conta", "id": a["msg_id"]},
        }
        for nome, fabrica in casos.items():
            with self.subTest(nome):
                aba = self._com_resposta(fabrica)
                aba.acks = [0]
                with envio.chave(f"relatorio:resp:{nome}"):
                    r1 = self.enviar(aba, self.TEXTO, tentativas=3)
                    r2 = self.enviar(aba, self.TEXTO, tentativas=3)
                self.assertEqual([envio.codigo(r[1]) for r in (r1, r2)], [envio.INCERTO, envio.INCERTO], (r1, r2))
                self.assertEqual(aba.disparos(), 1, "um disparo so")
                self.assert_privado(r1[1], r2[1], self.diario())
                self.assertNotIn("DETALHE_LIVRE", r1[1] + self.diario())

            with self.subTest(nome, mensagem="ja aceita"):
                aba = self._com_resposta(fabrica)
                with envio.chave(f"relatorio:aceita:{nome}"):
                    r1 = self.enviar(aba, self.TEXTO, tentativas=3)
                    r2 = self.enviar(aba, self.TEXTO, tentativas=3)
                self.assertEqual(envio.codigo(r1[1]), envio.INCERTO, r1)
                self.assertTrue(r2[0], "a leitura posterior do canal reconcilia")
                self.assertEqual(aba.disparos(), 1, "um disparo so")

    def test_recusa_exata_e_conhecida_libera_nova_tentativa(self):
        aba = aba_padrao()
        original = aba._enviar
        aba._enviar = lambda a: {"enviado": False, "motivo": "chat_ausente"}
        with envio.chave("relatorio:recusa"):
            r1 = self.enviar(aba, self.TEXTO, tentativas=1)
            aba._enviar = original
            r2 = self.enviar(aba, self.TEXTO, tentativas=1)
        self.assertEqual((envio.codigo(r1[1]), r2[0], aba.disparos()), (envio.DESTINO_AUSENTE, True, 1), (r1, r2))


class ProvaDeIdentidadeTest(R2):
    def test_leitura_devolve_outro_id_nao_confirma(self):
        for nome, troca in (("outro", lambda i: i + "Z"), ("ausente", lambda i: None)):
            with self.subTest(nome):
                aba = aba_padrao()
                js = aba.js

                def ler(a, _js=js, _troca=troca):
                    m = _js(a)
                    if a["op"] == "msg" and m.get("existe"):
                        m = {**m, "id": _troca(a["id"])}
                    return m

                aba.js = ler
                ok, info = self.enviar(aba, f"CORPO_SINTETICO {nome}", tentativas=1)
                self.assertFalse(ok, info)
                self.assertEqual(envio.codigo(info), envio.INCERTO)

    def test_conta_e_destino_trocados_depois_do_sucesso_nao_herdam_confirmacao(self):
        with envio.chave("relatorio:troca"):
            aba = aba_padrao()
            self.assertTrue(self.enviar(aba)[0])
            (Path(self._tmp.name) / "config.json").write_text(json.dumps({"conta_esperada": OUTRA_CONTA}), encoding="utf-8")
            nova = AbaFalsa().chat("90002@lid", "Voce", t=1)
            nova.conta, nova.lid = OUTRA_CONTA, "90002@lid"
            ok, info = self.enviar(nova)
        self.assertFalse(ok, info)
        self.assertEqual(nova.disparos(), 0)
        self.assertEqual(self.saidas(nova, "90002@lid"), [])


class AbaESessaoTest(R2):
    def test_so_a_origem_https_exata_do_whatsapp_e_usada(self):
        for url in ("https://exemplo.invalid/?volta=web.whatsapp.com", "https://web.whatsapp.com.exemplo.invalid/",
                    "http://web.whatsapp.com/", "https://web.whatsapp.com@exemplo.invalid/",
                    "https://web.whatsapp.com:8443/"):
            with self.subTest(url):
                aba = aba_padrao()
                pg = PaginaFalsa(aba)
                pg.url = url
                with mock.patch.object(rr, "sync_playwright", playwright_falso(pg)):
                    ok, info = rr.enviar_whatsapp(f"CORPO_SINTETICO {url}", tentativas=1)
                self.assertEqual((ok, envio.codigo(info)), (False, envio.SESSAO), info)
                self.assertEqual(aba.disparos(), 0)

    def test_sessao_sem_autenticacao_explicita_nao_dispara(self):
        for nome, valor in (("falsa", False), ("ausente", None), ("texto", "true")):
            with self.subTest(nome):
                aba = aba_padrao()
                js = aba.js

                def estado(a, _js=js, _v=valor):
                    r = _js(a)
                    if a["op"] == "estado":
                        r = {k: v for k, v in r.items() if k != "autenticado"}
                        if _v is not None:
                            r["autenticado"] = _v
                    return r

                aba.js = estado
                ok, info = self.enviar(aba, f"CORPO_SINTETICO {nome}", tentativas=1)
                self.assertFalse(ok, info)
                self.assertEqual(aba.disparos(), 0)


class TitularDaPosseTest(R2):
    def setUp(self):
        super().setUp()
        self._p_pegar.stop()
        self._p_soltar.stop()

    def _tentar(self, saida):
        def run(cmd, **_k):
            quem = cmd[cmd.index("--quem") + 1]
            return subprocess.CompletedProcess(cmd, 0, stdout=saida.format(quem=quem), stderr="")

        with mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)), mock.patch.object(rr.subprocess, "run", side_effect=run):
            return rr._adquirir_posse_zap("central-compras: envio whatsapp [1-abcd]", espera_max_s=0)

    def test_titular_tem_de_ser_exato(self):
        ruins = (
            "ok: posse do zap josemardp com 'outra sessao' até 13/12 21:00:00 (pedido de {quem})",
            "ok: posse do zap josemardp com 'outra sessao ({quem})' até 13/12 21:00:00 (renove antes)",
            "ok: posse do zap esdra com '{quem}' até 13/12 21:00:00 (renove antes)",
            "ok: posse do zap josemardp com '{quem} e outra' até 13/12 21:00:00 (renove antes)",
            "ok: posse do zap josemardp com '{quem}' até 13/12 21:00:00 (renove antes)\nRECUSADO: depois",
            "ok: posse {quem}",
        )
        for saida in ruins:
            with self.subTest(saida):
                self.assertFalse(self._tentar(saida)[0])

    def test_saida_real_do_auxiliar_vale(self):
        for saida in ("ok: posse do zap josemardp com '{quem}' até 13/12 21:00:00 (renove antes)",
                      "ok: posse do zap josemardp com '{quem}' ate 13/12 21:00 (renove antes)"):
            with self.subTest(saida):
                self.assertTrue(self._tentar(saida)[0])


# ============================================================================ 3. identidade da entrega
class RepeticaoAposQuedaTest(R2):
    """Alerta vencido revalidado em minutos diferentes: o prefixo muda, a entrega nao."""

    TEXTO = "CORPO_SINTETICO alerta vencido"

    def _rodar(self, acks_primeira):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="alerta:1:abc", tipo="alerta", oferta_id=1,
                    ttl_min=1, agora_dt=AGORA - dt.timedelta(hours=1))
        aba = aba_padrao()
        aba.acks = acks_primeira

        def canal_que_morre(t):
            rr.enviar_whatsapp(t)
            raise Morte()                      # o canal respondeu e o processo morreu antes do UPDATE

        with self.canal(aba):
            with self.assertRaises(Morte):
                outbox.drenar(con, canal_que_morre, revalidar=lambda _o: (True, "ativa"), agora_dt=AGORA)
            aba.chats[LID]["msgs"][-1]["acks"] = [2]        # o aceite chega depois
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=lambda _o: (True, "ativa"), agora_dt=AGORA + dt.timedelta(minutes=7))
        self.assertEqual(len(self.saidas(aba, LID)), 1, "uma mensagem para um item")
        self.assertEqual(self.linhas(con)[0]["desfecho"], "enviado")

    def test_queda_depois_de_confirmado(self):
        self._rodar([1])

    def test_queda_depois_de_incerto_seguido_de_aceite(self):
        self._rodar([0])

    def test_recupera_pelo_diario_mesmo_com_a_aba_ocupada(self):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:q:2")
        aba = aba_padrao()

        def canal_que_morre(t):
            rr.enviar_whatsapp(t)
            raise Morte()

        with self.canal(aba):
            with self.assertRaises(Morte):
                outbox.drenar(con, canal_que_morre)
            self.posse_pegar.return_value = (False, "ocupada")
            res = outbox.drenar(con, rr.enviar_whatsapp)
        self.assertTrue(res[0][1], res)
        self.assertEqual((aba.disparos(), self.linhas(con)[0]["desfecho"], self.linhas(con)[0]["tentativas"]), (1, "enviado", 1))

    def test_queda_antes_do_disparo_fica_bloqueado(self):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:q:1")
        aba = aba_padrao()
        aba.ganchos["enviar"] = mock.Mock(side_effect=Morte())
        with self.canal(aba):
            with self.assertRaises(Morte):
                outbox.drenar(con, rr.enviar_whatsapp)
            del aba.ganchos["enviar"]
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual(aba.disparos(), 0)
        self.assertEqual(self.linhas(con)[0]["desfecho"], envio.DESFECHO_INCERTO)


class RevalidacaoTest(R2):
    def test_pendencia_de_outro_conteudo_nao_dispensa_revalidar_alerta_vencido(self):
        con = self.banco()
        _enfileirar(con, "CORPO_SINTETICO oferta nova", "[tempo_esgotado] x", entrega="candidato:7", tipo="alerta",
                    oferta_id=7, ttl_min=1, agora_dt=AGORA - dt.timedelta(hours=1))
        aba = aba_padrao()
        aba.mensagem(LID, "CORPO_SINTETICO oferta velha", ack=2)
        _marcar_incerto("candidato:7", aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1], "CORPO_SINTETICO oferta velha",
                        ent_h=envio.hash_texto("CORPO_SINTETICO oferta velha"))
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=lambda _o: (False, "encerrada"), agora_dt=AGORA)
        self.assertEqual(aba.disparos(), 0, "alerta vencido sem revalidacao nao sai")
        self.assertEqual(self.linhas(con)[0]["desfecho"], "descartado_revalidacao")


class MudancaDeChaveTest(R2):
    MSG = "CORPO_SINTETICO mesmo relatorio"

    def setUp(self):
        super().setUp()
        self.addCleanup(gc.collect)   # a morte simulada deixa o banco aberto; fecha antes de apagar a pasta

    def _ciclo(self, texto=None):
        pasta = Path(self._tmp.name)
        return ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                    montar_mensagem=lambda *a, **k: texto or self.MSG, estado_path=pasta / "e.json",
                                    hist_path=pasta / "h.jsonl", enviar_zap=True, enviar_fn=rr.enviar_whatsapp,
                                    persistir=False, pausa_retentativa_s=-1)

    def test_mesmo_relatorio_duas_vezes_com_posse_negada_na_segunda(self):
        aba = aba_padrao()
        aba.falha_no_disparo = True
        with self.canal(aba):
            self._ciclo()
            aba.falha_no_disparo = False
            self.posse_pegar.return_value = (False, "ocupada")
            self._ciclo()
            self.posse_pegar.return_value = (True, "posse simulada")
            con = self.banco()
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual(aba.disparos(), 1)
        self.assertEqual([r["desfecho"] for r in self.linhas(con)], [envio.DESFECHO_INCERTO], "um item, incerto")

    def test_queda_antes_de_enfileirar_e_posse_negada_depois(self):
        aba = aba_padrao()
        aba.falha_no_disparo = True
        with self.canal(aba):
            with mock.patch.object(outbox, "enfileirar", side_effect=Morte()), self.assertRaises(Morte):
                self._ciclo()
            aba.falha_no_disparo = False
            self.posse_pegar.return_value = (False, "ocupada")
            self._ciclo()
        con = self.banco()
        self.assertEqual([r["desfecho"] for r in self.linhas(con)], [envio.DESFECHO_INCERTO])
        self.assertEqual(aba.disparos(), 1)

    def test_nenhuma_falha_anterior_ao_envio_apaga_a_incerteza(self):
        aba = aba_padrao()
        aba.enter_envia = False
        with self.canal(aba), mock.patch.object(rr.PortaPlaywright, "preparar",
                                                side_effect=lambda *_a, **_k: aba.pronto):   # sem esperar 20 s de prontidao
            r1 = envio.chamar(rr.enviar_whatsapp, self.MSG, "k:incerta")
            aba.enter_envia = True
            self.posse_pegar.return_value = (False, "ocupada")
            r2 = envio.chamar(rr.enviar_whatsapp, self.MSG, "k:incerta")
            self.posse_pegar.return_value = (True, "ok")
            aba.pronto = False
            r3 = envio.chamar(rr.enviar_whatsapp, self.MSG, "k:incerta")
        self.assertEqual([envio.codigo(r[1]) for r in (r1, r2, r3)], [envio.INCERTO] * 3, (r1, r2, r3))
        self.assertEqual(aba.disparos(), 1)


class SucessoHerdadoTest(R2):
    def test_excecao_com_outro_conteudo_na_mesma_chave_e_segundo(self):
        fixo = dt.datetime(2026, 12, 13, 10, 0, 0)
        with mock.patch.object(envio, "_agora", return_value=fixo):
            def confirma(t):
                envio.marcar("k:h", "tentativa", msg="G000001AB", alvo_h=envio.hash_id(LID), hash_texto=envio.hash_texto(t))
                envio.marcar("k:h", "confirmado")
                return envio.resultado(envio.CONFIRMADO, "x")

            def quebra(_t):
                raise RuntimeError("antes de qualquer registro")

            self.assertTrue(envio.chamar(confirma, "CORPO X", "k:h")[0])
            ok, info = envio.chamar(quebra, "CORPO Y", "k:h")
        self.assertFalse(ok, info)

    def test_resultado_sem_booleano_estrito_nao_confirma_nem_homologa(self):
        for ret in ((1, "[incerto] x"), ("false", "[incerto] x"), (1, "[confirmado] x"), (1, "ok"), ("false", "texto"),
                    (None, "texto"), None, True, ("so um",)):
            with self.subTest(ret=ret):
                ok, info = envio.chamar(lambda _t, r=ret: r, "x", "k:estrito")
                self.assertIs(ok, False, info)
                self.assertEqual(envio.codigo(info), envio.INCERTO)
        for ret in ((1, "[incerto] x"), ("false", "[incerto] x")):
            with self.subTest(teste_entrega=ret), mock.patch.object(ativacao.maquina, "pode_rodar", return_value=(True, "")):
                res = ativacao.teste_entrega(confirmo=True, enviar_fn=lambda _t, r=ret: r, agora=AGORA)
                self.assertEqual((res["enviado"], res["confirmado_no_chat"]), (False, False), res)
                self.assertFalse((Path(self._tmp.name) / "radar" / ativacao.ARQ_TESTE).exists())

    def test_adaptadores_legitimos_continuam_valendo(self):
        self.assertEqual(envio.chamar(lambda _t: (True, "ok"), "x", "k:a"), (True, "ok"))
        self.assertEqual(envio.chamar(lambda _t: (False, "sem rede"), "x", "k:b"), (False, "sem rede"))


class ConfirmacaoEmExcessoTest(R2):
    TEXTO = "CORPO_SINTETICO oferta igual"

    def test_duas_entregas_de_texto_identico_nao_dividem_confirmacao(self):
        con = self.banco()
        a = _enfileirar(con, self.TEXTO, "[incerto] x", entrega="candidato:1")
        b = _enfileirar(con, self.TEXTO, "[incerto] y", entrega="candidato:2")
        self.assertNotEqual(a, b)
        aba = aba_padrao()
        aba.mensagem(LID, self.TEXTO, ack=2)
        _marcar_incerto("candidato:1", aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1], self.TEXTO)
        _marcar_incerto("candidato:2", "G999999ZZ", self.TEXTO)
        with self.canal(aba):
            res = rr.reconciliar_incertos()
        self.assertEqual(outbox.aplicar_reconciliacao(con, res), [a])
        self.assertEqual([r["desfecho"] for r in self.linhas(con)], ["enviado", envio.DESFECHO_INCERTO])


class ConfirmacaoPerdidaTest(R2):
    def test_queda_entre_reconciliar_e_atualizar_a_fila_e_recuperavel(self):
        con = self.banco()
        oid = _enfileirar(con, "CORPO_SINTETICO item", "[incerto] x", entrega="relatorio:rec:1")
        aba = aba_padrao()
        aba.mensagem(LID, "CORPO_SINTETICO item", ack=2)
        _marcar_incerto("relatorio:rec:1", aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1], "CORPO_SINTETICO item")
        with self.canal(aba):
            rr.reconciliar_incertos()                  # o diario confirmou; o processo cai antes de atualizar a fila
            res = rr.reconciliar_incertos()            # proxima execucao
        self.assertEqual(res, [])
        self.assertEqual(outbox.aplicar_reconciliacao(con, res), [oid])
        self.assertEqual(self.linhas(con)[0]["desfecho"], "enviado")
        self.assertEqual(aba.disparos(), 0)


class LeituraDesatualizadaTest(R2):
    """Outra execucao resolve X e registra Y incerto na mesma chave entre a listagem e a gravacao."""

    X, Y = "CORPO_SINTETICO versao X", "CORPO_SINTETICO versao Y"

    def _preparar(self):
        aba = aba_padrao()
        aba.mensagem(LID, self.X, ack=2)
        msg_x = aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1]
        aba.mensagem(LID, self.Y, ack=0)
        msg_y = aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1]
        _marcar_incerto("candidato:5", msg_x, self.X)

        def outra_execucao(*_a, **_k):
            envio.marcar("candidato:5", "confirmado")
            envio.marcar("candidato:5", "tentativa", msg=msg_y, alvo_h=envio.hash_id(LID), hash_texto=envio.hash_texto(self.Y))
            return True, "posse simulada"

        return aba, msg_y, outra_execucao

    def _conferir(self, aba, msg_y):
        self.assertEqual(envio.situacao("candidato:5")["msg"], msg_y, "a referencia nova nao pode ser sobrescrita")
        self.assertIn(envio.situacao("candidato:5")["estado"], envio.PENDENTE)
        with envio.chave("candidato:5"):
            ok, info = self.enviar(aba, self.Y)
        self.assertEqual((ok, envio.codigo(info), aba.disparos()), (False, envio.INCERTO, 0), info)

    def test_troca_antes_de_pegar_a_posse(self):
        aba, msg_y, outra = self._preparar()
        self.posse_pegar.side_effect = outra
        with self.canal(aba):
            res = rr.reconciliar_incertos()
        self.assertIn("leitura: pendente", res[0]["motivo"], "leu a tentativa ATUAL, relida depois de pegar a posse")
        self.posse_pegar.side_effect = None
        self._conferir(aba, msg_y)

    def test_troca_durante_a_leitura_do_canal(self):
        aba, msg_y, outra = self._preparar()

        def durante(a):
            del a.ganchos["msg"]
            outra()

        aba.ganchos["msg"] = durante
        with self.canal(aba):
            rr.reconciliar_incertos()
        self._conferir(aba, msg_y)

    def test_reconciliacao_le_dentro_da_trava_de_envio(self):
        aba, _msg_y, _ = self._preparar()
        with self.canal(aba), mock.patch.object(rr.trava, "aguardar", side_effect=rr.trava.TravaOcupada("x")):
            res = rr.reconciliar_incertos()
        self.assertEqual({r["estado"] for r in res}, {"sem_leitura"})


class LegadoTest(R2):
    def test_item_antigo_sem_identidade_herda_o_bloqueio_da_chave_de_origem(self):
        texto = "CORPO_SINTETICO legado"
        con = self.banco()
        con.execute("INSERT INTO outbox (criado_em, origem, texto, tentativas, ultimo_erro, tipo, expira_em) VALUES (?,?,?,1,?,?,?)",
                    ("2026-12-13 09:00:00", "rastreador-ares", texto, "[posse_ocupada] x", "relatorio", "2099-01-01 00:00:00"))
        con.commit()
        envio.marcar(f"relatorio:rastreador-ares:{envio.hash_texto(texto)}", "tentativa", msg="G888888AB",
                     alvo_h=envio.hash_id(LID), hash_texto=envio.hash_texto(texto))
        aba = aba_padrao()
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual(aba.disparos(), 0)
        self.assertEqual(self.linhas(con)[0]["desfecho"], envio.DESFECHO_INCERTO)

    def test_incerto_antigo_sem_prova_continua_bloqueado(self):
        con = self.banco()
        _enfileirar(con, "CORPO_SINTETICO sem diario", "[incerto] x")
        self.assertEqual(outbox.aplicar_reconciliacao(con, []), [])
        self.assertEqual(outbox.pendentes(con, 10), [])
        self.assertEqual(self.linhas(con)[0]["desfecho"], envio.DESFECHO_INCERTO)

    def test_registro_confirmado_da_r1_nao_reenvia_quando_o_prefixo_muda(self):
        con = self.banco()
        oid = _enfileirar(con, "CORPO_SINTETICO r1", "[tempo_esgotado] x", tipo="alerta", oferta_id=3, ttl_min=1,
                          agora_dt=AGORA - dt.timedelta(hours=1))
        envio.marcar(f"outbox:{oid}", "confirmado", msg="G1234567", alvo_h=envio.hash_id(LID),
                     hash_texto=envio.hash_texto("prefixo antigo CORPO_SINTETICO r1"))
        aba = aba_padrao()
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=lambda _o: (True, "ativa"), agora_dt=AGORA)
        self.assertEqual((aba.disparos(), self.linhas(con)[0]["desfecho"]), (0, "enviado"))


class MigracaoTest(R2):
    def test_coluna_nova_e_aditiva_e_reversivel_em_copia_sintetica(self):
        caminho = Path(self._tmp.name) / "copia.db"
        con = sqlite3.connect(str(caminho))
        con.row_factory = sqlite3.Row
        db.migrar(con, 4)
        con.execute("INSERT INTO outbox (criado_em, origem, texto) VALUES ('2026-12-13 09:00:00','o','CORPO_SINTETICO velho')")
        con.commit()
        self.assertEqual(db.migrar(con), [5])
        linha = con.execute("SELECT * FROM outbox").fetchone()
        self.assertIsNone(linha["entrega"])
        # o codigo anterior grava com as colunas que conhece: continua valendo no esquema novo
        con.execute("INSERT INTO outbox (criado_em, origem, texto, tentativas, ultimo_erro, tipo, expira_em, oferta_id, desfecho) "
                    "VALUES ('2026-12-13 09:05:00','o','antigo',1,'e','relatorio','2099-01-01 00:00:00',NULL,NULL)")
        con.commit()
        self.assertEqual(db.reverter(con, 4), [5])
        self.assertNotIn("entrega", [c[1] for c in con.execute("PRAGMA table_info(outbox)")])
        self.assertEqual(con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 2)
        con.close()


# ============================================================================ 4. prazo
class Relogio:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, float(s))


class PrazoTest(R2):
    def setUp(self):
        super().setUp()
        self.relogio = Relogio()
        for p in (mock.patch("time.monotonic", self.relogio.monotonic), mock.patch("time.sleep", self.relogio.sleep)):
            p.start()
            self.addCleanup(p.stop)

    def _avanca(self, s):
        def f(*_a, **_k):
            self.relogio.t += s
        return f

    def test_tempo_gasto_antes_do_disparo_impede_o_disparo(self):
        for ponto in ("posse", "estado", "chats", "gerar_id"):
            with self.subTest(ponto):
                aba = aba_padrao()
                if ponto == "posse":
                    def pega(*_a, **_k):
                        self.relogio.t += 50
                        return True, "ok"
                    self.posse_pegar.side_effect = pega
                else:
                    self.posse_pegar.side_effect = None
                    aba.ganchos[ponto] = self._avanca(50)
                with envio.prazo(30):
                    ok, info = self.enviar(aba, f"CORPO_SINTETICO {ponto}")
                self.assertEqual(aba.disparos(), 0, info)
                self.assertEqual((ok, envio.codigo(info)), (False, envio.TEMPO), info)
                self.assertNotIn('"tentativa"', self.diario(), "sem saldo nem chega a registrar tentativa")

    def test_tempo_gasto_entre_o_registro_e_o_disparo(self):
        aba = aba_padrao()
        marcar = envio.marcar

        def lento(ch, estado, **c):
            marcar(ch, estado, **c)
            if estado == "tentativa":
                self.relogio.t += 50

        with envio.chave("k:lento"), envio.prazo(30), mock.patch.object(envio, "marcar", side_effect=lento):
            ok, info = self.enviar(aba)
        self.assertEqual((aba.disparos(), envio.codigo(info)), (0, envio.TEMPO), info)
        self.assertEqual(envio.situacao("k:lento")["estado"], "abortado", "nada saiu: nao fica incerto")

    def test_tempo_estourado_no_disparo_ou_na_confirmacao_fica_incerto(self):
        for ponto in ("enviar", "msg"):
            with self.subTest(ponto):
                aba = aba_padrao()
                aba.acks = [0]
                aba.ganchos[ponto] = self._avanca(50)
                antes = self.relogio.t
                with envio.prazo(30):
                    ok, info = self.enviar(aba, f"CORPO_SINTETICO {ponto}", tentativas=3)
                self.assertEqual((aba.disparos(), envio.codigo(info)), (1, envio.INCERTO), info)
                self.assertLess(self.relogio.t - antes, 60, "nao fica esperando alem do prazo")

    def test_chamadas_bloqueantes_recebem_o_saldo_como_limite(self):
        tempos = {}
        aba = aba_padrao()
        base = aba.js

        def js(a):
            if "limite_ms" in a:
                tempos[a["op"]] = a["limite_ms"]
            return base(a)

        aba.js = js
        pg = PaginaFalsa(aba)

        class Br:
            contexts = [type("Ctx", (), {"pages": [pg]})()]

        def conectar(_u, **k):
            tempos["cdp"] = k.get("timeout")
            return Br()

        @contextlib.contextmanager
        def fabrica():
            yield type("P", (), {"chromium": type("Ch", (), {"connect_over_cdp": staticmethod(conectar)})()})()

        def run(cmd, **k):
            tempos[cmd[2]] = k.get("timeout")
            quem = cmd[cmd.index("--quem") + 1]
            return subprocess.CompletedProcess(cmd, 0, stdout=f"ok: posse do zap josemardp com '{quem}' até 13/12 21:00:00 (renove antes)", stderr="")

        self._p_pegar.stop()
        with mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)), mock.patch.object(rr.subprocess, "run", side_effect=run), \
                mock.patch.object(rr, "sync_playwright", fabrica), envio.prazo(12):
            ok, info = rr.enviar_whatsapp("CORPO_SINTETICO limites")
        self.assertTrue(ok, info)
        self.assertLessEqual(tempos["pegar"], 12)
        self.assertLessEqual(tempos["cdp"], 12_000)
        for op in ("gerar_id", "enviar", "msg"):
            self.assertLessEqual(tempos[op], 12_000, tempos)
            self.assertGreater(tempos[op], 0)

    def test_varredura_320s_de_coleta_e_50s_no_id_nao_dispara_e_conserva_o_item(self):
        con = self.banco()
        outbox.enfileirar(con, "CORPO_SINTETICO pendente", "rastreador-ares", "[tempo_esgotado] x", agora_dt=AGORA - dt.timedelta(minutes=30))
        aba = aba_padrao()
        aba.ganchos["gerar_id"] = self._avanca(50)
        inicio = self.relogio.t
        with self.canal(aba):
            varredura.executar(enviar=True, enviar_fn=rr.enviar_whatsapp, coletores={"falsa": lambda _c: self._avanca(320)() or []},
                               fontes_cfg={"falsa": {}}, agora=AGORA)
        linha = self.linhas(con)[0]
        self.assertEqual(aba.disparos(), 0, f"disparo aos {self.relogio.t - inicio:.0f} s")
        self.assertEqual((linha["desfecho"], linha["enviado_em"]), (None, None))

    def test_fila_sem_saldo_conserva_o_item_sem_gastar_tentativa(self):
        con = self.banco()
        outbox.enfileirar(con, "CORPO_SINTETICO pendente", "rastreador-ares", "[tempo_esgotado] x")
        with envio.prazo(2):
            res = outbox.drenar(con, rr.enviar_whatsapp)
        self.assertFalse(res[0][1])
        self.assertEqual((self.linhas(con)[0]["tentativas"], self.linhas(con)[0]["desfecho"]), (1, None))


# ============================================================================ 5. ponte JS real com WPP falso
@unittest.skipUnless(shutil.which("node"), "node nao instalado: a ponte JS nao pode ser exercitada")
class PonteJsR2Test(unittest.TestCase):
    HARNESS = r"""
const porta = %s;
const LID = '90001@lid', CONTA = '550090000000@c.us', OUTRO = '551191111222@c.us';
const ID = 'true_' + LID + '_3EB0ABCDEF12';
const nunca = () => new Promise(() => {});
function wpp(o) {
  o = Object.assign({autenticado: true, msgs: {}, remotas: {}, chats: [LID, OUTRO]}, o || {});
  const W = {
    isReady: true, enviados: [],
    conn: {isMainReady: () => true, isAuthenticated: () => o.autenticado,
           getMyUserId: () => ({_serialized: CONTA}), getMyUserLid: () => ({_serialized: LID})},
    whatsapp: {ChatStore: {get: id => o.chats.includes(id) ? {id: {_serialized: id}} : undefined, getModelsArray: () => []},
               MsgStore: {get: id => o.msgs[id]},
               MsgKey: o.semChave ? undefined : {fromString: s => ({toString: () => o.reserializa ? s + '_x' : s,
                                                  fromMe: s.startsWith('true_'), remote: {toString: () => s.split('_')[1]}})}},
    chat: {generateMessageID: o.idNunca ? nunca : async id => ({toString: () => 'true_' + id + '_3EB0ABCDEF12_out'}),
           getMessageById: async id => { if (o.remotas[id]) return o.remotas[id]; throw Object.assign(new Error('nao achou'), {code: 'msg_not_found'}); /* como a wa-js 4.8.5: WPPError msg_not_found */ },
           sendTextMessage: async (id, texto, opt) => { W.enviados.push({id, texto, opt});
              if (o.envioNunca) return nunca(); return {id: o.outroId || opt.messageId}; }},
  };
  return W;
}
(async () => {
  const out = {};
  const env = (W, a) => { global.window = {WPP: W, location: {origin: 'https://web.whatsapp.com'}}; return porta(a); };
  const tenta = async (W, a) => { try { return await Promise.race([env(W, a),
        new Promise(ok => setTimeout(() => ok({travou: true}), 1500).unref())]); } catch (e) { return {excecao: true}; } };
  const vivo = setTimeout(() => {}, 20000);
  const base = {op: 'enviar', id: LID, texto: 'CORPO', msg_id: ID, conta: '550090000000', limite_ms: 100};
  let W;
  const caso = async (nome, o, a) => { W = wpp(o); out[nome] = await tenta(W, a); out[nome + '_n'] = W.enviados.length;
                                       out[nome + '_opt'] = W.enviados.length ? W.enviados[0].opt : null; };
  await caso('ok', {}, base);
  await caso('out', {}, Object.assign({}, base, {msg_id: ID + '_out'}));
  await caso('outro_id', {outroId: ID + 'Z'}, base);
  await caso('sem_auth', {autenticado: false}, base);
  await caso('auth_texto', {autenticado: 'true'}, base);
  await caso('prazo', {}, Object.assign({}, base, {ate_ms: Date.now() - 1}));
  await caso('reserializa', {reserializa: true}, base);
  await caso('sem_msgkey', {semChave: true}, base);
  for (const [nome, id] of [['in', ID + '_in'], ['participante', ID + '_' + CONTA], ['terceiro', 'true_' + OUTRO + '_3EB0ABCDEF12'],
                            ['recebida', 'false_' + LID + '_3EB0ABCDEF12']])
    await caso('id_' + nome, {}, Object.assign({}, base, {msg_id: id}));
  await caso('envio_nunca', {envioNunca: true}, base);
  await caso('gerar_nunca', {idNunca: true}, {op: 'gerar_id', id: LID, conta: '550090000000', limite_ms: 100});
  await caso('gerar', {}, {op: 'gerar_id', id: LID, conta: '550090000000', limite_ms: 100});
  await caso('gerar_sem_auth', {autenticado: false}, {op: 'gerar_id', id: LID, conta: '550090000000'});
  await caso('msg_sem_auth', {autenticado: false}, {op: 'msg', id: ID, conta: '550090000000'});
  const m = {id: {toString: () => ID + 'Z', fromMe: true, remote: {_serialized: LID}}, ack: 1, type: 'chat', body: 'CORPO'};
  await caso('msg_store', {msgs: {[ID]: m}}, {op: 'msg', id: ID, conta: '550090000000'});
  await caso('msg_busca', {remotas: {[ID]: m}}, {op: 'msg', id: ID, conta: '550090000000'});
  clearTimeout(vivo);
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as d:
            arq = Path(d) / "ponte.js"
            arq.write_text(cls.HARNESS % rr.JS_PORTA, encoding="utf-8")
            r = subprocess.run(["node", str(arq)], capture_output=True, text=True, encoding="utf-8", timeout=60)
        cls.out = json.loads(r.stdout.strip().splitlines()[-1])

    def test_autenticacao_exigida_no_disparo_e_na_leitura(self):
        for caso in ("sem_auth", "auth_texto"):
            self.assertEqual(self.out[caso], {"enviado": False, "motivo": "nao_autenticada"}, caso)
            self.assertEqual(self.out[caso + "_n"], 0)
        self.assertEqual(self.out["gerar_sem_auth"], {"excecao": True})
        self.assertEqual(self.out["msg_sem_auth"], {"excecao": True})

    def test_envio_sem_efeito_de_leitura_e_devolve_o_id(self):
        self.assertEqual(self.out["ok"], {"enviado": True, "id": "true_90001@lid_3EB0ABCDEF12"})
        opt = self.out["ok_opt"]
        self.assertIs(opt["markIsRead"], False)
        self.assertIs(opt["waitForAck"], False)
        self.assertIs(opt["createChat"], False)
        self.assertEqual(self.out["outro_id"], {"enviado": True, "id": "true_90001@lid_3EB0ABCDEF12Z"}, "a ponte devolve o que veio")

    def test_formato_do_id_e_ida_e_volta(self):
        self.assertIs(self.out["out"]["enviado"], True)
        self.assertEqual(self.out["gerar"], "true_90001@lid_3EB0ABCDEF12_out")
        # S02-R3: sem MsgKey.fromString nao ha como provar o formato do id; a ponte recusa (a S02-R2 disparava nesse caso)
        self.assertEqual(self.out["sem_msgkey"], {"enviado": False, "motivo": "id_invalido"})
        self.assertEqual(self.out["sem_msgkey_n"], 0)
        for caso in ("id_in", "id_participante", "id_terceiro", "id_recebida", "reserializa"):
            with self.subTest(caso):
                self.assertEqual(self.out[caso], {"enviado": False, "motivo": "id_invalido"})
                self.assertEqual(self.out[caso + "_n"], 0)

    def test_prazo_e_chamadas_que_nao_voltam(self):
        self.assertEqual(self.out["prazo"], {"enviado": False, "motivo": "prazo"})
        self.assertEqual(self.out["prazo_n"], 0)
        self.assertEqual(self.out["envio_nunca"], {"excecao": True}, "disparo que nao volta vira excecao (incerto)")
        self.assertEqual(self.out["gerar_nunca"], {"excecao": True})

    def test_leitura_devolve_o_id_nas_duas_rotas(self):
        for rota in ("msg_store", "msg_busca"):
            self.assertEqual(self.out[rota].get("id"), "true_90001@lid_3EB0ABCDEF12Z", rota)


if __name__ == "__main__":
    unittest.main()
