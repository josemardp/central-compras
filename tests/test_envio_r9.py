"""S02-R9: regressao dos cinco impedimentos da revisao independente da S02-R8 (22/12/2026).

1. leitura antiga do SQLite (cursor ou transacao aberta) nao autoriza repetir a oferta;
2. descarte por revalidacao e tentativa em curso se coordenam pelo diario;
3. alerta desligado nao sai nem e recriado, mesmo se o descarte falhar;
4. fechamento com leitura parcial fica para nova conferencia (no maximo um enviado por prova);
5. a origem da raiz e da copia gravadas pela S02-R6 sobrevive em cada testemunha.

Tudo simulado em pasta temporaria: pagina, transporte, posse, relogio e banco sintetico. Sem WhatsApp real, CDP, auxiliar
real ou base oficial. `fase` devolve o estado completo (disparos, provas, todas as linhas da fila e diario).
"""

import contextlib
import datetime as dt
import json
import sqlite3
import threading
import unittest
from pathlib import Path
from unittest import mock

from radar import alertas, ciclo, db, envio, maquina, outbox, prioridade, ranking, varredura
from scripts import rastrear_robos_bf as rr
from tests import test_envio_r7 as r7
from tests import test_envio_r8 as r8
from tests.test_envio_r2 import _enfileirar
from tests.test_envio_r3 import AGORA
from tests.test_envio_seguro import LID, aba_padrao

K = "candidato:10"
DESLIGADO = {"alertas": {"enviar": False}}
LIGADO = {"alertas": {"enviar": True, "homologado_em": "2026-12-13 08:00"}, "prioridade": {"score_minimo": 0}}
DESCARTE = "descartado_alertas_desligados"


def _ativa(_oid):
    return True, "ativa"


class Base9(r8.Base8):
    def fase(self, nome, con, aba=None):  # noqa: ARG002 - o nome identifica a fase para quem registra a evidencia
        diario = {k: (envio.situacao(k) or {}).get("estado") for k in (K, self.kv())}
        return {"disparos": aba.disparos() if aba else None, "provas": len(self.provas(con)), "fila": self.outro_ve(), "diario": diario}

    def limpar_tudo(self, con):
        self.limpar_diario()
        for t in ("outbox", "candidatos_alerta"):
            con.execute(f"DELETE FROM {t}")
        con.commit()


# ============================================================================ 1. visao atual das equivalencias
class LeituraAntigaTest(Base9):
    @contextlib.contextmanager
    def _leitura_retida(self, con, modo):
        if modo == "begin":
            con.execute("BEGIN")
        cur = con.execute("SELECT * FROM schema_migracoes")
        cur.fetchone()                      # so a primeira linha: o cursor segura a fotografia do banco
        if modo != "cursor":
            cur.close()
        try:
            yield
        finally:
            cur.close()
            con.rollback()

    def _outra_rota(self, aba, ack):
        def b(cb):
            self.candidato(cb, 10, 7, self.TEXTO)
            aba.acks = [0]
            self.candidato_via_prioridade(cb, 10, rr.enviar_whatsapp)
            aba.chats[LID]["msgs"][-1]["acks"] = [ack]
            rr.reconciliar_incertos()
            aba.acks = [2]                  # o disparo repetido, se houvesse, seria aceito

        r8._em_outra_conexao(b)

    def _rodar(self, modo, ack, rota):
        con = self.banco()
        self.limpar_tudo(con)
        aba = aba_padrao()
        if rota == "fila":
            self.alerta(con, self.kv())
        self.fase("antes", con, aba)

        def pausado(texto):
            self._outra_rota(aba, ack)
            return rr.enviar_whatsapp(texto)

        with self.canal(aba):
            with self._leitura_retida(con, modo):
                if rota == "fila":
                    with contextlib.suppress(sqlite3.OperationalError):     # a conexao presa nao consegue gravar o resultado
                        outbox.drenar(con, pausado, agora_dt=AGORA)
                else:
                    ok, info = outbox.entregar(con, pausado, texto=self.TEXTO, origem="radar-alerta", tipo="alerta",
                                               entrega=self.kv(), oferta_id=7)
                    if not ok:
                        with contextlib.suppress(sqlite3.OperationalError):
                            _enfileirar(con, self.TEXTO, info, entrega=self.kv(), tipo="alerta", origem="radar-alerta",
                                        oferta_id=7, agora_dt=AGORA)
            depois = self.fase("depois", con, aba)
            rr.reconciliar_incertos()
            outbox.aplicar_reconciliacao(con)
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
            retomada = self.fase("retomada", con, aba)
        return depois, retomada

    def test_ack_negativo_um_disparo_e_uma_prova(self):
        for rota in ("origem", "fila"):
            for modo in ("cursor", "begin", "sem leitura retida"):
                with self.subTest(rota=rota, modo=modo):
                    for f in self._rodar(modo, -1, rota):
                        self.assertEqual((f["disparos"], f["provas"]), (1, 1), f)
                    # pela fila, a outra rota ja unificou o item na chave do candidato; pela origem, a prova passa para as duas
                    self.assertEqual(f["diario"], {K: "incerto", self.kv(): "incerto" if rota == "origem" else None}, f)
                    self.assertNotIn("enviado", f["fila"].values(), f)
                    self.assertNotIn(None, f["fila"].values(), f)

    def test_ack_positivo_um_disparo_e_um_enviado_no_maximo(self):
        for modo in ("cursor", "begin"):
            with self.subTest(modo=modo):
                _d, f = self._rodar(modo, 2, "fila")
                self.assertEqual((f["disparos"], f["provas"]), (1, 1), f)
                self.assertLessEqual(list(f["fila"].values()).count("enviado"), 1, f)

    def test_adocao_direta_tambem_ve_o_estado_atual(self):
        con = self.banco()
        aba = aba_padrao()
        with self.canal(aba), self._leitura_retida(con, "cursor"):
            self._outra_rota(aba, -1)
            blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7)
        self.assertIsNone(blq)              # a prova passou para esta chave: o canal so le
        self.assertTrue(envio.pendente(self.kv()))

    def test_oferta_independente_sai_mesmo_com_cursor_antigo(self):
        con = self.banco()
        aba = aba_padrao()
        with self.canal(aba), self._leitura_retida(con, "cursor"):
            self._outra_rota(aba, -1)
            ok, info = outbox.entregar(con, rr.enviar_whatsapp, texto="CORPO_SINTETICO outra oferta", origem="radar-alerta",
                                       tipo="alerta", entrega="candidato:20", oferta_id=8)
        self.assertEqual((ok, aba.disparos()), (True, 2), info)

    def test_descarte_novo_e_visto_com_cursor_antigo(self):
        for rota in ("fila", "origem"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                a1 = self.alerta(con, self.kv())
                aba = aba_padrao()

                def pausado(texto):
                    r8._em_outra_conexao(outbox.descartar_alertas)
                    return rr.enviar_whatsapp(texto)

                with self.canal(aba), self._leitura_retida(con, "cursor"):
                    if rota == "fila":
                        outbox.drenar(con, pausado, agora_dt=AGORA)
                    else:
                        _ok, info = outbox.entregar(con, pausado, texto=self.TEXTO, origem="radar-alerta", tipo="alerta",
                                                    entrega=self.kv(), oferta_id=7)
                        self.assertEqual(envio.codigo(info), envio.RETIRADO, info)
                self.assertEqual((aba.disparos(), self.outro_ve()), (0, {a1: DESCARTE}))

    def test_sem_visao_atual_nada_sai(self):
        con = self.banco()
        aba = aba_padrao()
        with self.canal(aba), mock.patch.object(db, "_conectar", side_effect=sqlite3.OperationalError("unable to open")):
            ok, _info = outbox.entregar(con, rr.enviar_whatsapp, texto=self.TEXTO, origem="radar-alerta", tipo="alerta",
                                        entrega=self.kv(), oferta_id=7)
        self.assertEqual((ok, aba.disparos()), (False, 0))


# ============================================================================ 2. tentativa e descarte por revalidacao
class TentativaEDescarteTest(Base9):
    DEPOIS = AGORA + dt.timedelta(days=1)

    def _corrida(self, *, ack=2, prazo_acaba=False):
        """B espera a revalidacao; A registra a tentativa; B recebe a resposta negativa antes de A chamar a porta."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, K)
        aba = aba_padrao()
        aba.acks = [ack]
        esperando, liberar, visto = threading.Event(), threading.Event(), {}

        def negativa(_oid):
            esperando.set()
            assert liberar.wait(8.0)
            return False, "inativa"

        orig = rr._sem_tempo

        def pausa():
            if not liberar.is_set() and (envio.situacao(K) or {}).get("estado") == "tentativa":
                liberar.set()
                assert pronto.wait(8.0)
                visto.update(self.fase("entre tentativa e porta", con, aba))
            return True if prazo_acaba and liberar.is_set() else orig()

        with self.canal(aba):
            th, pronto, erro = r7._disparar_em_thread(
                lambda cb: outbox.drenar(cb, rr.enviar_whatsapp, agora_dt=self.DEPOIS, revalidar=negativa))
            self.assertTrue(esperando.wait(8.0))
            with mock.patch.object(rr, "_sem_tempo", pausa):
                outbox.drenar(con, rr.enviar_whatsapp, agora_dt=self.DEPOIS, revalidar=_ativa)
            th.join(9.0)
            self.assertEqual(erro, [])
            depois = self.fase("depois", con, aba)
        return con, a1, aba, visto, depois

    def test_descarte_nao_se_conclui_com_tentativa_registrada(self):
        for ack, final in ((2, "enviado"), (-1, envio.DESFECHO_INCERTO)):
            with self.subTest(ack=ack):
                self.limpar_tudo(self.banco())
                con, a1, aba, visto, depois = self._corrida(ack=ack)
                self.assertEqual((visto["disparos"], visto["fila"][a1]), (0, None), visto)   # ninguem viu "descartado"
                self.assertEqual((depois["disparos"], depois["provas"], depois["fila"]), (1, 1, {a1: final}))
                with self.canal(aba):
                    outbox.drenar(con, rr.enviar_whatsapp, agora_dt=self.DEPOIS, revalidar=lambda _o: (False, "inativa"))
                self.assertEqual(self.fase("retomada", con, aba), depois)

    def test_tentativa_desfeita_devolve_o_item_para_nova_revalidacao(self):
        con, a1, aba, _visto, depois = self._corrida(prazo_acaba=True)
        self.assertEqual((depois["disparos"], depois["fila"]), (0, {a1: None}))
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=self.DEPOIS, revalidar=lambda _o: (False, "inativa"))
        f = self.fase("retomada", con, aba)
        self.assertEqual((f["disparos"], f["fila"]), (0, {a1: "descartado_revalidacao"}))

    def test_descarte_concluido_antes_da_tentativa_impede_o_disparo(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, K)
        aba = aba_padrao()

        def pausado(texto):
            r8._em_outra_conexao(lambda cb: outbox.drenar(cb, rr.enviar_whatsapp, agora_dt=self.DEPOIS, revalidar=lambda _o: (False, "x")))
            return rr.enviar_whatsapp(texto)

        with self.canal(aba):
            outbox.drenar(con, pausado, agora_dt=self.DEPOIS, revalidar=_ativa)
        self.assertEqual((aba.disparos(), self.outro_ve()), (0, {a1: "descartado_revalidacao"}))

    def test_tentativa_em_chave_equivalente_tambem_segura_o_descarte(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, K)

        def negativa(_oid):
            self.incerto(self.kv(), "3EB0R9000002")
            return False, "inativa"

        with self.canal(aba_padrao()):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=self.DEPOIS, revalidar=negativa)
        self.assertEqual(self.outro_ve(), {a1: None})

    def test_diario_ilegivel_no_descarte_conserva_o_item(self):
        con = self.banco()
        a1 = self.alerta(con, K)
        orig, quebrado = envio.situacao, []

        def negativa(_oid):
            quebrado.append(1)
            return False, "inativa"

        def ler(ch):
            if quebrado:
                raise envio.DiarioIlegivel("transitorio")
            return orig(ch)

        with self.canal(aba_padrao()), mock.patch.object(envio, "situacao", ler):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=self.DEPOIS, revalidar=negativa)
        self.assertEqual(self.outro_ve(), {a1: None})

    def test_trava_de_estado_livre_durante_o_disparo(self):
        con = self.banco()
        self.alerta(con, K)
        aba = aba_padrao()
        livre = []

        def tentar():
            with contextlib.suppress(envio.EstadoOcupado), envio.exclusao_estado(espera_s=1.0):
                livre.append(1)

        def gancho(_a):
            th = threading.Thread(target=tentar)
            th.start()
            th.join(5.0)

        aba.ganchos["enviar"] = gancho
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        self.assertEqual((aba.disparos(), livre), (1, [1]))


# ============================================================================ 3. alerta desligado
class AlertaDesligadoTest(Base9):
    def _fila(self, com_relatorio=False):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        ids = [self.alerta(con, K)]
        if com_relatorio:                   # tres alertas na frente: o relatorio nao pode perder a vez para eles
            ids += [_enfileirar(con, f"{self.TEXTO} {n}", "[tempo_esgotado] x", entrega=f"candidato:{n}", tipo="alerta",
                                origem="radar-alerta", oferta_id=n, agora_dt=AGORA) for n in (31, 32)]
            ids.append(_enfileirar(con, "CORPO_SINTETICO relatorio elegivel", "[tempo_esgotado] x", entrega="relatorio:z",
                                   agora_dt=AGORA))
        return con, ids, aba_padrao()

    def _varrer(self, aba, regras, con=None, **patches):
        with contextlib.ExitStack() as st:
            st.enter_context(self.canal(aba))
            st.enter_context(mock.patch.object(ranking, "carregar_regras", side_effect=lambda *a, **k: regras))
            st.enter_context(mock.patch.object(varredura, "revalidar_oferta", return_value=(True, "ativa")))
            if con is not None:
                st.enter_context(mock.patch.object(db, "abrir", return_value=con))
            for nome, fn in patches.items():
                st.enter_context(mock.patch.object(outbox, nome, fn))
            return varredura.executar(coletores={"fake": lambda _c: []}, fontes_cfg={}, agora=AGORA, enviar_fn=rr.enviar_whatsapp)

    def _gatilho(self, con):
        con.execute("CREATE TRIGGER falha BEFORE UPDATE OF desfecho ON outbox WHEN NEW.desfecho = 'descartado_alertas_desligados' "
                    "BEGIN SELECT RAISE(ABORT, 'erro simulado'); END")
        con.commit()

    def test_banco_ocupado_so_durante_o_descarte(self):
        con, (a1,), aba = self._fila()
        presa = self.banco()
        presa.execute("BEGIN IMMEDIATE")
        con.execute("PRAGMA busy_timeout=100")
        orig, falhas = outbox.descartar_alertas, []

        def descarte(*a):
            try:
                return orig(*a)
            except sqlite3.Error as exc:
                falhas.append(str(exc))
                raise
            finally:
                presa.rollback()

        self._varrer(aba, DESLIGADO, con, descartar_alertas=descarte)
        self.assertEqual(len(falhas), 1)
        self.assertEqual((aba.disparos(), self.outro_ve()), (0, {a1: None}))
        self._varrer(aba, DESLIGADO)        # retomada: agora o descarte funciona
        f = self.fase("retomada", self.banco(), aba)
        self.assertEqual((f["disparos"], f["fila"]), (0, {a1: DESCARTE}))

    def test_descarte_abortado_preserva_o_relatorio_elegivel(self):
        con, ids, aba = self._fila(com_relatorio=True)
        self._gatilho(con)
        self._varrer(aba, DESLIGADO)
        f = self.fase("depois", con, aba)
        self.assertEqual((f["disparos"], f["fila"]), (1, {ids[0]: None, ids[1]: None, ids[2]: None, ids[3]: "enviado"}))

    def test_ciclo_de_relatorio_nao_envia_alerta_desligado(self):
        con, ids, aba = self._fila(com_relatorio=True)
        con.execute("UPDATE outbox SET expira_em='2099-01-01 00:00:00'")      # o ciclo usa o relogio do sistema
        con.commit()
        p = Path(self._tmp.name)
        with self.canal(aba), mock.patch.object(ranking, "carregar_regras", side_effect=lambda *a, **k: DESLIGADO), \
                mock.patch.object(maquina, "pode_rodar", return_value=(True, "")):
            rc = ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                      montar_mensagem=lambda *a, **k: "CORPO_SINTETICO do ciclo", estado_path=p / "e.json",
                                      hist_path=p / "h.jsonl", enviar_zap=True, enviar_fn=rr.enviar_whatsapp, pausa_retentativa_s=-1)
        self.assertEqual((rc, aba.disparos()), (0, 2))        # o relatorio do ciclo e o que esperava na fila
        self.assertEqual(self.outro_ve(), {ids[0]: None, ids[1]: None, ids[2]: None, ids[3]: "enviado"})

    def test_desligar_durante_a_drenagem_com_descarte_falhando(self):
        con, ids, aba = self._fila(com_relatorio=True)
        self._gatilho(con)
        regras = json.loads(json.dumps(LIGADO))
        con.execute("UPDATE candidatos_alerta SET estado='expirado'")
        con.commit()

        def desliga(_a):
            regras["alertas"]["enviar"] = False
            aba.ganchos.pop("gerar_id")

        aba.ganchos["gerar_id"] = desliga   # a 1a conferencia passou; a chave geral muda antes da tentativa
        self._varrer(aba, regras)
        f = self.fase("depois", con, aba)
        self.assertEqual(f["disparos"], 0, f)
        self.assertEqual(f["fila"], {i: None for i in ids})
        self.assertEqual([r["tentativas"] for r in self.linhas(con)], [1, 1, 1, 1])     # nada gastou tentativa
        self._varrer(aba, regras)
        self.assertEqual((aba.disparos(), self.outro_ve()[ids[3]]), (1, "enviado"))

    def test_alerta_retirado_nao_segura_o_relatorio_da_mesma_drenagem(self):
        con, (a1,), aba = self._fila()
        rel = _enfileirar(con, "CORPO_SINTETICO relatorio seguinte", "[tempo_esgotado] x", entrega="relatorio:s", agora_dt=AGORA)
        ligado = [True]

        def pausado(texto):
            ligado[0] = False
            return rr.enviar_whatsapp(texto)

        with self.canal(aba):
            outbox.drenar(con, pausado, agora_dt=AGORA, alertas_ligados=lambda: ligado[0])
        self.assertEqual((aba.disparos(), self.outro_ve()), (1, {a1: None, rel: "enviado"}))

    def test_item_retirado_durante_a_espera_nao_e_recriado(self):
        for canal_volta in (True, False):   # False: o canal desiste (posse ocupada) sem chegar a conferir a fila
            with self.subTest(canal_volta=canal_volta):
                self.limpar_tudo(self.banco())
                con, (a1,), aba = self._fila()

                def pausado(texto):
                    r8._em_outra_conexao(outbox.descartar_alertas)
                    return rr.enviar_whatsapp(texto) if canal_volta else envio.resultado(envio.POSSE, "ocupada")

                with self.canal(aba):
                    estado, _m = self.candidato_via_prioridade(con, 10, pausado)
                    f = self.fase("depois", con, aba)
                    self.assertEqual((f["disparos"], f["fila"]), (0, {a1: DESCARTE}), f)
                    self.assertNotEqual(estado, "enviado")
                    outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
                f = self.fase("retomada", con, aba)
                self.assertEqual((f["disparos"], f["fila"]), (0, {a1: DESCARTE}), f)

    def test_desligar_com_candidato_sem_item_na_fila(self):
        """Sem linha para descartar, o desligamento durante o preparo tambem vale: nada sai e nada entra na fila."""
        for op in ("estado", "gerar_id"):
            with self.subTest(op=op):
                con = self.banco()
                self.limpar_tudo(con)
                self.candidato(con, 10, 7, self.TEXTO)
                con.execute("UPDATE candidatos_alerta SET preco_final=10, score=90")
                con.commit()
                regras = json.loads(json.dumps(LIGADO))
                aba = aba_padrao()
                aba.ganchos[op] = lambda _a, r=regras: r["alertas"].update(enviar=False)
                self._varrer(aba, regras)
                self.assertEqual((aba.disparos(), self.outro_ve()), (0, {}))
                self.assertGreater(aba.acoes["gerar_id"] if op == "gerar_id" else 1, 0)

    def test_enfileirar_reconfere_a_chave_geral(self):
        """Desligamento entre a volta do canal e a gravacao na fila: nada e criado. O `[incerto]` ja disparou e fica registrado."""
        con = self.banco()

        def enfileirar(info, **kw):
            return outbox.enfileirar(con, self.TEXTO, "radar-alerta", info, oferta_id=7, agora_dt=AGORA,
                                     **{"tipo": "alerta", "entrega": K, **kw})

        self.assertEqual(enfileirar("[posse_ocupada] x", alertas_ligados=lambda: False), 0)
        self.assertEqual(self.outro_ve(), {})
        a1 = enfileirar("[incerto] x", alertas_ligados=lambda: False)
        a2 = enfileirar("[posse_ocupada] x", alertas_ligados=lambda: False, tipo="relatorio", entrega="relatorio:k")
        self.assertEqual(self.outro_ve(), {a1: envio.DESFECHO_INCERTO, a2: None})

    def test_rota_direta_da_varredura_nao_recria_o_alerta_desligado(self):
        from tests import test_radar_fontes_e_alertas as tfa

        regras = ranking.carregar_regras(operacao=False)
        regras["alertas"].update(enviar=True, homologado_em="2026-11-21 09:00")
        con = self.banco()
        for i, preco in enumerate((1250.0, 1230.0, 1199.98, 1240.0, 1260.0)):
            dia = (tfa.AGORA - dt.timedelta(days=3) + dt.timedelta(hours=12 * i)).strftime("%Y-%m-%d %H:%M")
            con.execute("INSERT INTO observacoes (origem, produto, coletado_em, preco_entregue, onde, hash) VALUES (?,?,?,?,?,?)",
                        ("rastreador-robos", "k800_pro_127v", dia, preco, "KaBuM", f"h{i}"))
        con.commit()
        aba = aba_padrao()
        with self.canal(aba):
            r = varredura.processar_oferta(con, tfa.AlertasETudoJuntoTest._oferta(None), varredura.catalogo.carregar(), regras,
                                           rr.enviar_whatsapp, tfa.AGORA, alertas_ligados=lambda: False)
        self.assertTrue(r["acao"].startswith("falha"), r["acao"])       # chegou a rota de envio
        self.assertEqual((aba.disparos(), self.outro_ve()), (0, {}))

    def test_configuracao_ilegivel_vale_como_desligado(self):
        with mock.patch.object(ranking, "carregar_regras", side_effect=OSError("disco")):
            self.assertFalse(alertas.ligados_agora())
        for cfg, esperado in ((LIGADO, True), (DESLIGADO, False), ({"alertas": {"enviar": True}}, False), ({}, False)):
            with mock.patch.object(ranking, "carregar_regras", return_value=cfg):
                self.assertEqual(alertas.ligados_agora(), esperado)

    def test_falha_comum_do_canal_ainda_guarda_o_alerta_ligado(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.candidato_via_prioridade(con, 10, lambda _t: envio.resultado(envio.POSSE, "ocupada"))
        self.assertEqual(list(self.outro_ve().values()), [None])


# ============================================================================ 4. fechamento com leitura parcial
class LeituraParcialTest(Base9):
    def _montar(self, n):
        con = self.banco()
        self.limpar_tudo(con)
        self.candidato(con, 10, 7, self.TEXTO)
        ids = [self.alerta(con, K)]
        self.montar_aba_49h(self.kv(), "3EB0R9000004")
        if n == 2:
            ids.append(self.alerta(con, self.kv()))
            self.marcar_enviado(con, ids[1])
            self.assertTrue(envio.herdar(K, self.kv(), self.ent_h()))
        return con, ids

    @contextlib.contextmanager
    def _falha_unica(self, quando):
        """Uma unica DiarioIlegivel, na primeira leitura em que `quando(chave, ordem)` vale."""
        orig, falhou, n = envio.situacao, [], [0]

        def ler(ch):
            n[0] += 1
            if not falhou and quando(ch, n[0]):
                falhou.append(ch)
                raise envio.DiarioIlegivel("transitorio")
            return orig(ch)

        with mock.patch.object(envio, "situacao", ler):
            yield falhou

    def _fechar(self, con, modo):
        if modo == "tentativas":
            con.execute("UPDATE outbox SET tentativas=? WHERE desfecho IS NULL", (outbox.MAX_TENTATIVAS,))
            con.commit()
            outbox.encerrar_vencidas(con, AGORA)
        else:
            outbox.descartar_alertas(con)

    def test_falha_na_chave_equivalente_deixa_para_nova_conferencia(self):
        for modo in ("desligados", "tentativas"):
            for n in (1, 2):
                with self.subTest(modo=modo, linhas=n):
                    con, ids = self._montar(n)
                    antes = self.fase("antes", con)["fila"]
                    with self._falha_unica(lambda ch, _n: ch == self.kv()) as falhou:
                        self._fechar(con, modo)
                    self.assertEqual(len(falhou), 1)
                    self.assertEqual(self.fase("depois", con)["fila"], antes)
                    self._fechar(con, modo)
                    f = self.fase("retomada", con)
                    esperado = {ids[0]: "enviado"} if n == 1 else {ids[0]: envio.DESFECHO_DUPLICATA, ids[1]: "enviado"}
                    self.assertEqual((f["provas"], f["fila"]), (1, esperado))

    def test_falha_em_qualquer_leitura_nunca_perde_a_prova_nem_duplica(self):
        for n in (1, 2):
            for ordem in range(1, 40):
                con, ids = self._montar(n)
                with self._falha_unica(lambda _ch, k, o=ordem: k == o) as falhou:
                    outbox.descartar_alertas(con)
                if not falhou:
                    break
                with self.subTest(linhas=n, leitura=ordem):
                    self.assertNotIn(DESCARTE, self.outro_ve().values())
                    self.assertNotIn(envio.DESFECHO_INCERTO, self.outro_ve().values())
                    outbox.descartar_alertas(con)
                    self.assertEqual(list(self.outro_ve().values()).count("enviado"), 1, self.outro_ve())
                    self.assertNotIn(None, self.outro_ve().values())
            self.assertGreater(ordem, 3)

    def test_item_antigo_sem_identidade_com_leitura_parcial(self):
        con = self.banco()
        a1 = self.legado(con, self.TEXTO, tipo="alerta", origem="radar-alerta", oferta_id=7)
        self.montar_aba_49h(self.kv(), "3EB0R9000005")
        with self._falha_unica(lambda ch, _n: ch == self.kv()):
            outbox.descartar_alertas(con)
        self.assertEqual(self.outro_ve(), {a1: None})
        outbox.descartar_alertas(con)
        self.assertEqual(self.outro_ve(), {a1: "enviado"})

    def test_relatorio_vencido_sem_conferencia_nao_sai_e_nao_toma_a_vez(self):
        con = self.banco()
        velhos = [_enfileirar(con, f"CORPO_SINTETICO velho {n}", "[tempo_esgotado] x", entrega=f"relatorio:v{n}",
                              agora_dt=AGORA - dt.timedelta(days=3)) for n in range(3)]
        novo = _enfileirar(con, "CORPO_SINTETICO novo", "[tempo_esgotado] x", entrega="relatorio:n", agora_dt=AGORA)
        aba = aba_padrao()
        orig = outbox._levantar

        def parcial(c, chave, *a):
            if chave.startswith("relatorio:v"):
                raise envio.DiarioIlegivel("transitorio")
            return orig(c, chave, *a)

        with self.canal(aba):
            with mock.patch.object(outbox, "_levantar", parcial):
                outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
            self.assertEqual((aba.disparos(), self.outro_ve()), (1, {**{v: None for v in velhos}, novo: "enviado"}))
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        self.assertEqual((aba.disparos(), self.outro_ve()), (1, {**{v: "expirado_ttl" for v in velhos}, novo: "enviado"}))


# ============================================================================ 5. origem da raiz e da copia da S02-R6
class OrigemDaRaizTest(Base9):
    TESTEMUNHAS = (envio.ARQ_PENDENTES, envio.ARQ_DIARIO, envio.ARQ_SOMBRA)
    _cru = r8.OrigemEmCopiaAntigaTest._cru
    _so = r8.OrigemEmCopiaAntigaTest._so
    _identidade = r8.OrigemEmCopiaAntigaTest._identidade

    def _lista_da_r6(self):
        """A lista da S02-R6 so guardava as referencias, nunca a origem (nem da raiz nem da copia)."""
        pend = envio._ler_pendentes()
        for v in pend.values():
            for c in envio.ORIGEM_CAMPOS:
                v.pop(c, None)
        envio._gravar_atomico(envio._arq_pendentes(), json.dumps(pend))

    def _par(self):
        return self._identidade(K), self._identidade(self.kv())

    def test_raiz_e_copia_mantem_a_origem_em_cada_testemunha(self):
        for testemunha in self.TESTEMUNHAS:
            with self.subTest(testemunha=testemunha):
                con = self.banco()
                self.limpar_tudo(con)
                self.candidato(con, 10, 7, self.TEXTO)
                self._cru(K, "incerto", 3, via="fila_antiga", item_fila=10)
                self._cru(self.kv(), "incerto", 2, via="herdado", herdado_de=K)
                self._lista_da_r6()
                self.assertEqual((self._par(), self.fase("antes", con)["provas"]), (("item:10", "item:10"), 1))
                envio._compactar()
                self._so(testemunha)
                self.assertEqual((self._par(), self.fase("depois", con)["provas"]), (("item:10", "item:10"), 1))
                for ch in (K, self.kv()):
                    envio.marcar(ch, "incerto", motivo="relido")
                self.assertEqual((self._par(), self.fase("retomada", con)["provas"]), (("item:10", "item:10"), 1))

    def test_raiz_relida_sem_repetir_a_origem(self):
        """A R6 regravava a raiz sem a origem: so o registro mais antigo da mesma tentativa a guarda."""
        for estado in ("incerto", "confirmado"):
            for testemunha in self.TESTEMUNHAS[0 if estado == "incerto" else 1:]:
                with self.subTest(estado=estado, testemunha=testemunha):
                    self.limpar_diario()
                    self._cru(K, "incerto", 3, via="fila_antiga", item_fila=10)
                    self._cru(self.kv(), "incerto", 2, via="herdado", herdado_de=K)
                    self._cru(K, estado, 1, motivo="relido")
                    self._lista_da_r6()
                    if estado == "confirmado":
                        pend = envio._ler_pendentes()
                        pend.pop(K)
                        envio._gravar_atomico(envio._arq_pendentes(), json.dumps(pend))
                    envio._compactar()
                    self._so(testemunha)
                    self.assertEqual(self._par(), ("item:10", "item:10"))

    def test_uma_testemunha_completa_a_outra(self):
        """O diario compactado pela R6 so tem o ultimo registro (sem origem); a testemunha SQLite guarda o primeiro."""
        self._cru(K, "incerto", 3, via="fila_antiga", item_fila=10)
        self._cru(K, "confirmado", 1)
        envio._arq().write_text(envio._arq().read_text(encoding="utf-8").splitlines()[-1] + "\n", encoding="utf-8")
        envio._gravar_atomico(envio._arq_pendentes(), "{}")
        envio._compactar()
        self._so(envio.ARQ_DIARIO)
        self.assertEqual(self._identidade(K), "item:10")

    def test_origem_ausente_ou_de_outra_tentativa_nao_e_inventada(self):
        self._cru("sem", "incerto", 2)
        self._cru("orfa", "incerto", 2, herdado_de="sumiu")
        self._cru("nova", "incerto", 5, item_fila=10)
        self._cru("nova", "abortado", 4)
        self._cru("nova", "incerto", 2)
        self._cru("outro", "incerto", 5, item_fila=11, ent_h="outro-conteudo")
        self._cru("outro", "incerto", 2)
        self._lista_da_r6()
        envio._compactar()
        for testemunha in (None, *self.TESTEMUNHAS):
            with self.subTest(testemunha=testemunha):
                fonte = {r["chave"]: r for r in ([*envio._ler_registros()] if testemunha in (None, envio.ARQ_DIARIO)
                                                 else envio._sombra_ler() if testemunha == envio.ARQ_SOMBRA
                                                 else [{**v, "chave": k} for k, v in envio._ler_pendentes().items()])}
                for ch in ("sem", "orfa", "nova", "outro"):
                    self.assertIsNone(fonte[ch].get("item_fila"), ch)
                    self.assertIsNone(fonte[ch].get("origem_prova"), ch)


if __name__ == "__main__":
    unittest.main()
