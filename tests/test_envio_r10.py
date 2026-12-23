"""S02-R10: regressao dos tres achados do parecer da S02-R9 (22/12/2026).

1. no ponto do disparo, retirada ocorrida depois do inicio desta chamada (em qualquer chave equivalente, mesmo que o item
   nao existisse antes ou que a conexao esteja com leitura antiga) bloqueia o disparo; descarte anterior ao inicio nao bloqueia
   oferta nova e legitima;
2. ao gravar na fila depois de falha do canal, releitura sob a mesma trava impede recriar linha de entrega retirada na
   prioridade, na rota direta da varredura e em varredura.executar completa com drenagem do ciclo de relatorios; falha comum
   sem descarte continua indo para a fila e [incerto] continua registrado;
3. ao recuperar a origem pela cadeia de copias, respeita o limite da tentativa (tentativa ou abortado), inclusive com
   registros gravados pelo codigo real da S02-R6 (7df4938), com as tres testemunhas juntas e isoladas.

Tudo simulado em pasta temporaria: pagina, transporte, posse, relogio e banco sintetico. Sem WhatsApp real, CDP, auxiliar
real ou base oficial.
"""

import contextlib
import datetime as dt
import json
import sqlite3
import subprocess
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from radar import alertas, ciclo, db, envio, maquina, outbox, prioridade, ranking, varredura
from scripts import rastrear_robos_bf as rr
from tests import test_envio_r8 as r8
from tests import test_envio_r9 as r9
from tests.test_envio_r2 import _enfileirar
from tests.test_envio_r3 import AGORA
from tests.test_envio_r5 import CONTA_H, _msg_valida, _ref
from tests.test_envio_seguro import LID, aba_padrao

K = "candidato:10"
DESCARTE_REV = "descartado_revalidacao"
DESCARTE_OFF = "descartado_alertas_desligados"
REPO_DIR = Path(__file__).resolve().parent.parent
LIGADO = {"alertas": {"enviar": True, "homologado_em": "2026-12-13 08:00"}, "prioridade": {"score_minimo": 0}}


def _carregar_envio_r6():
    """Carrega radar/envio.py da revisao real 7df4938 em modulo isolado."""
    codigo = subprocess.run(
        ["git", "show", "7df4938:radar/envio.py"],
        cwd=REPO_DIR, capture_output=True, text=True, encoding="utf-8", check=True,
    ).stdout
    mod = types.ModuleType("radar._envio_r6_hist")
    mod.__package__ = "radar"
    mod.__file__ = "7df4938:radar/envio.py"
    exec(compile(codigo, mod.__file__, "exec"), mod.__dict__)
    return mod


def _ativa(_oid):
    return True, "ativa"


def _inativa(_oid):
    return False, "inativa"


_ORIG_ENFILEIRAR = outbox.enfileirar


def _enfileirar_real(con, texto, erro, *, entrega, tipo="relatorio", origem="rastreador-robos", oferta_id=None, agora_dt=None):
    return _ORIG_ENFILEIRAR(con, texto, origem, erro, tipo=tipo, oferta_id=oferta_id, agora_dt=agora_dt, entrega=entrega)


class Base10(r9.Base9):
    def _leitura_retida(self, con, modo):
        return r9.LeituraAntigaTest._leitura_retida(self, con, modo)

    def _incluir_e_descartar(self, entrega_b, desfecho_tipo, *, legado=False, texto=None):
        """Executa em outra conexao: inclui item (opcionalmente legado) e o descarta."""
        txt = self.TEXTO if texto is None else texto

        def b(cb):
            if legado:
                oid = _enfileirar_real(cb, txt, "[tempo_esgotado] x", entrega=None, tipo="alerta",
                                      origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2))
            else:
                oid = _enfileirar_real(cb, txt, "[tempo_esgotado] x", entrega=entrega_b, tipo="alerta",
                                      origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2))
            if desfecho_tipo == DESCARTE_REV:
                outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao deve chamar"),
                              agora_dt=AGORA, revalidar=_inativa)
            else:
                outbox.descartar_alertas(cb, "desligado na espera")
            return oid

        r8._em_outra_conexao(b)

    def _descartar_existente(self, desfecho_tipo):
        def b(cb):
            if desfecho_tipo == DESCARTE_REV:
                outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao deve chamar"),
                              agora_dt=AGORA, revalidar=_inativa)
            else:
                outbox.descartar_alertas(cb, "desligado na espera")

        r8._em_outra_conexao(b)

    def _preparar_rota_direta(self, con, *, oferta_id_desejado=None):
        from tests import test_radar_fontes_e_alertas as tfa

        regras = ranking.carregar_regras(operacao=False)
        regras["alertas"].update(enviar=True, homologado_em="2026-11-21 09:00")
        for i, preco in enumerate((1250.0, 1230.0, 1199.98, 1240.0, 1260.0)):
            dia = (tfa.AGORA - dt.timedelta(days=3) + dt.timedelta(hours=12 * i)).strftime("%Y-%m-%d %H:%M")
            con.execute(
                "INSERT INTO observacoes (origem, produto, coletado_em, preco_entregue, onde, hash) VALUES (?,?,?,?,?,?)",
                ("rastreador-robos", "k800_pro_127v", dia, preco, "KaBuM", f"h10_{i}"),
            )
        con.commit()
        of = tfa.AlertasETudoJuntoTest._oferta(None)
        if oferta_id_desejado is not None:
            con.execute(
                "INSERT INTO ofertas (id, fonte, canal, id_externo, titulo, url, loja, preco_anunciado, detectado_em, ultima_vista_em) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (oferta_id_desejado, of.fonte, of.canal, "pre-seed", of.titulo, of.url, of.loja, 1500.0, "2026-11-20 09:00:00", "2026-11-20 09:00:00"),
            )
            con.commit()
        return regras, of, tfa.AGORA


# ============================================================================ 1. retirada no ponto do disparo
class RetiradaNoPontoDoDisparoTest(Base10):
    def test_item_inexistente_incluido_e_descartado_na_espera(self):
        for chave_b, legado in ((self.kv(), False), (K, False), (None, True)):
            for desfecho in (DESCARTE_REV, DESCARTE_OFF):
                with self.subTest(chave_b=chave_b or "legado", desfecho=desfecho):
                    con = self.banco()
                    self.limpar_tudo(con)
                    self.candidato(con, 10, 7, self.TEXTO)
                    aba = aba_padrao()
                    antes = self.fase("antes", con, aba)
                    self.assertEqual(antes["fila"], {})

                    def pausado(texto, cb=chave_b, leg=legado, desf=desfecho):
                        self._incluir_e_descartar(cb, desf, legado=leg)
                        return rr.enviar_whatsapp(texto)

                    with self.canal(aba):
                        ok, info = outbox.entregar(con, pausado, texto=self.TEXTO, origem="radar-alerta", tipo="alerta",
                                                   entrega=self.kv(), oferta_id=7)
                        depois = self.fase("depois", con, aba)
                        rr.reconciliar_incertos()
                        outbox.aplicar_reconciliacao(con)
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA, revalidar=_inativa)
                        retomada = self.fase("retomada", con, aba)

                    self.assertEqual((ok, envio.codigo(info)), (False, envio.RETIRADO), info)
                    self.assertEqual((depois["disparos"], depois["provas"]), (0, 0), depois)
                    self.assertEqual(list(depois["fila"].values()), [desfecho], depois)
                    self.assertEqual((retomada["disparos"], retomada["provas"]), (0, 0), retomada)
                    self.assertEqual(retomada["fila"], depois["fila"], retomada)

    def test_leitura_antiga_com_item_existente_ou_novo_descartado(self):
        for modo in ("cursor", "begin"):
            for pre_existente in (False, True):
                with self.subTest(modo=modo, pre_existente=pre_existente):
                    con = self.banco()
                    self.limpar_tudo(con)
                    self.candidato(con, 10, 7, self.TEXTO)
                    if pre_existente:
                        r8._em_outra_conexao(lambda cb: _enfileirar(
                            cb, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                            origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2),
                        ))
                    aba = aba_padrao()

                    def pausado(texto, pre=pre_existente):
                        if pre:
                            self._descartar_existente(DESCARTE_REV)
                        else:
                            self._incluir_e_descartar(K, DESCARTE_REV)
                        return rr.enviar_whatsapp(texto)

                    with self.canal(aba):
                        with self._leitura_retida(con, modo):
                            ok, info = outbox.entregar(con, pausado, texto=self.TEXTO, origem="radar-alerta",
                                                       tipo="alerta", entrega=self.kv(), oferta_id=7)
                        depois = self.fase("depois", con, aba)
                        rr.reconciliar_incertos()
                        outbox.aplicar_reconciliacao(con)
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA, revalidar=_inativa)
                        retomada = self.fase("retomada", con, aba)

                    self.assertEqual((ok, envio.codigo(info)), (False, envio.RETIRADO), info)
                    self.assertEqual((depois["disparos"], depois["provas"]), (0, 0), depois)
                    self.assertEqual(list(depois["fila"].values()), [DESCARTE_REV], depois)
                    self.assertEqual((retomada["disparos"], retomada["provas"]), (0, 0), retomada)
                    self.assertEqual(retomada["fila"], depois["fila"], retomada)

    def test_descarte_anterior_ao_inicio_nao_bloqueia_oferta_nova_legitima(self):
        for desfecho in (DESCARTE_REV, DESCARTE_OFF):
            for modo in ("sem leitura retida", "cursor", "begin"):
                with self.subTest(desfecho=desfecho, modo=modo):
                    con = self.banco()
                    self.limpar_tudo(con)
                    self.candidato(con, 10, 7, self.TEXTO)
                    aba = aba_padrao()

                    ctx = self._leitura_retida(con, modo) if modo != "sem leitura retida" else contextlib.nullcontext()
                    with self.canal(aba):
                        with ctx:
                            # Criado e descartado por outra conexao DEPOIS de `con` prender sua visao, mas ANTES de `entregar` iniciar!
                            self._incluir_e_descartar(K, desfecho)
                            antes = self.fase("antes", con, aba)
                            self.assertEqual(list(antes["fila"].values()), [desfecho])

                            ok, info = outbox.entregar(con, rr.enviar_whatsapp, texto=self.TEXTO, origem="radar-alerta",
                                                       tipo="alerta", entrega=self.kv(), oferta_id=7)
                        depois = self.fase("depois", con, aba)
                        rr.reconciliar_incertos()
                        outbox.aplicar_reconciliacao(con)
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA, revalidar=_inativa)
                        retomada = self.fase("retomada", con, aba)

                    self.assertEqual((ok, envio.codigo(info)), (True, envio.CONFIRMADO), info)
                    self.assertEqual((depois["disparos"], depois["provas"]), (1, 1), depois)
                    self.assertEqual(depois["diario"][self.kv()], "confirmado", depois)
                    self.assertEqual((retomada["disparos"], retomada["provas"]), (1, 1), retomada)
                    self.assertEqual(retomada["fila"], antes["fila"], retomada)

    def test_descarte_antigo_mais_novo_na_espera_bloqueia(self):
        con = self.banco()
        self.limpar_tudo(con)
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        self._incluir_e_descartar(K, DESCARTE_REV)
        antes = self.fase("antes", con, aba)
        self.assertEqual(len(antes["fila"]), 1)

        def pausado(texto):
            self._incluir_e_descartar(self.kv(), DESCARTE_REV)
            return rr.enviar_whatsapp(texto)

        with self.canal(aba):
            ok, info = outbox.entregar(con, pausado, texto=self.TEXTO, origem="radar-alerta", tipo="alerta",
                                       entrega=self.kv(), oferta_id=7)
            depois = self.fase("depois", con, aba)

        self.assertEqual((ok, envio.codigo(info)), (False, envio.RETIRADO), info)
        self.assertEqual((depois["disparos"], depois["provas"]), (0, 0), depois)
        self.assertEqual(len(depois["fila"]), 2, depois)
        self.assertEqual(list(depois["fila"].values()), [DESCARTE_REV, DESCARTE_REV], depois)

    def test_trava_de_estado_livre_durante_disparo_na_origem(self):
        con = self.banco()
        self.limpar_tudo(con)
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        livre = []

        def gancho(_a):
            def tentar():
                with contextlib.suppress(envio.EstadoOcupado), envio.exclusao_estado(espera_s=1.0):
                    livre.append(1)

            th = threading.Thread(target=tentar)
            th.start()
            th.join(5.0)

        aba.ganchos["enviar"] = gancho
        with self.canal(aba):
            ok, info = outbox.entregar(con, rr.enviar_whatsapp, texto=self.TEXTO, origem="radar-alerta", tipo="alerta",
                                       entrega=self.kv(), oferta_id=7)
        self.assertEqual((ok, aba.disparos(), livre), (True, 1, [1]), info)


# ============================================================================ 2. enfileirar apos falha do canal
class EnfileirarAposDescarteTest(Base10):
    def _interceptar_enfileirar(self, acao_antes):
        orig = outbox.enfileirar
        retornos = []

        def wrapped(*args, **kwargs):
            acao_antes()
            ret = orig(*args, **kwargs)
            retornos.append(ret)
            return ret

        return mock.patch.object(outbox, "enfileirar", wrapped), retornos

    def test_prioridade_nao_recria_linha_apos_descarte_no_intervalo(self):
        for desfecho in (DESCARTE_REV, DESCARTE_OFF):
            for pre_existente in (True, False):
                with self.subTest(desfecho=desfecho, pre_existente=pre_existente):
                    con = self.banco()
                    self.limpar_tudo(con)
                    self.candidato(con, 10, 7, self.TEXTO)
                    if pre_existente:
                        a1 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                                         origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2))
                    antes = self.fase("antes", con)
                    aba = aba_padrao()

                    def descartar(pre=pre_existente, desf=desfecho):
                        if pre:
                            self._descartar_existente(desf)
                        else:
                            self._incluir_e_descartar(self.kv(), desf)

                    patch_enf, retornos = self._interceptar_enfileirar(descartar)
                    with self.canal(aba), patch_enf:
                        estado, motivo = self.candidato_via_prioridade(
                            con, 10, lambda _t: envio.resultado(envio.POSSE, "ocupada")
                        )
                        depois = self.fase("depois", con, aba)
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA, revalidar=_inativa)
                        retomada = self.fase("retomada", con, aba)

                    self.assertEqual(retornos, [0], (estado, motivo, depois, antes))
                    self.assertEqual((depois["disparos"], depois["provas"]), (0, 0), depois)
                    self.assertEqual(list(depois["fila"].values()), [desfecho], depois)
                    if pre_existente:
                        self.assertEqual(depois["fila"], {a1: desfecho}, depois)
                    self.assertEqual((retomada["disparos"], retomada["fila"]), (0, depois["fila"]), retomada)

    def test_rota_direta_da_varredura_nao_recria_linha_apos_descarte_no_intervalo(self):
        for pre_existente in (True, False):
            with self.subTest(pre_existente=pre_existente):
                con = self.banco()
                self.limpar_tudo(con)
                con.execute("DELETE FROM observacoes")
                con.execute("DELETE FROM alertas")
                con.execute("DELETE FROM ofertas")
                con.commit()
                regras, of, agora_t = self._preparar_rota_direta(con)
                msg_esperada = None
                if pre_existente:
                    of_cp = varredura.Oferta(**{**of.__dict__})
                    res_m = varredura.processar_oferta(
                        con, of_cp, varredura.catalogo.carregar(), regras,
                        lambda _m: (False, "[posse_ocupada] captura"), agora_t, persistir=True,
                    )
                    self.assertTrue(res_m["acao"].startswith("falha"), res_m)
                    row_m = con.execute("SELECT oferta_id, texto FROM outbox ORDER BY id DESC LIMIT 1").fetchone()
                    oid_alvo, msg_esperada = int(row_m["oferta_id"]), row_m["texto"]
                    con.execute("DELETE FROM outbox")
                    con.execute("DELETE FROM alertas")
                    con.execute("UPDATE ofertas SET preco_anunciado=1500.0 WHERE id=?", (oid_alvo,))
                    con.commit()
                    a1 = _enfileirar(
                        con, msg_esperada, "[tempo_esgotado] x",
                        entrega=f"alerta:{oid_alvo}:{envio.hash_texto(msg_esperada)}", tipo="alerta",
                        origem="radar-alerta", oferta_id=oid_alvo, agora_dt=agora_t - dt.timedelta(hours=2),
                    )
                aba = aba_padrao()

                orig_enf = outbox.enfileirar
                retornos = []

                def wrapped(c_arg, texto_arg, *a, **kw):
                    def b(cb):
                        if not pre_existente:
                            oid = kw.get("oferta_id")
                            _enfileirar_real(
                                cb, texto_arg, "[tempo_esgotado] x",
                                entrega="candidato:99", tipo="alerta",
                                origem="radar-alerta", oferta_id=oid, agora_dt=agora_t - dt.timedelta(hours=2),
                            )
                        outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao deve chamar"),
                                      agora_dt=agora_t, revalidar=_inativa)

                    r8._em_outra_conexao(b)
                    ret = orig_enf(c_arg, texto_arg, *a, **kw)
                    retornos.append(ret)
                    return ret

                with self.canal(aba), mock.patch.object(outbox, "enfileirar", wrapped):
                    r = varredura.processar_oferta(
                        con, of, varredura.catalogo.carregar(), regras,
                        lambda _t: envio.resultado(envio.POSSE, "ocupada"), agora_t,
                    )
                    depois = self.fase("depois", con, aba)
                    outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t, revalidar=_inativa)
                    retomada = self.fase("retomada", con, aba)

                self.assertTrue(r["acao"].startswith("falha"), r["acao"])
                self.assertEqual(retornos, [0], (r, depois))
                self.assertEqual((depois["disparos"], depois["provas"]), (0, 0), depois)
                self.assertEqual(list(depois["fila"].values()), [DESCARTE_REV], depois)
                if pre_existente:
                    self.assertEqual(depois["fila"], {a1: DESCARTE_REV}, depois)
                self.assertEqual((retomada["disparos"], retomada["fila"]), (0, depois["fila"]), retomada)

    def test_varredura_executar_completa_com_drenagem_do_ciclo_de_relatorios(self):
        for com_descarte in (True, False):
            with self.subTest(com_descarte=com_descarte):
                con = self.banco()
                self.limpar_tudo(con)
                regras = json.loads(json.dumps(LIGADO))
                # Insere oferta e candidato elegivel
                con.execute(
                    "INSERT OR REPLACE INTO ofertas (id, fonte, canal, id_externo, titulo, url, loja, preco_anunciado, detectado_em, ultima_vista_em) "
                    "VALUES (7, 'promobit', 'c', 'x', 'Prod', 'https://ex/7', 'KaBuM', 10.0, ?, ?)",
                    (AGORA.strftime("%Y-%m-%d %H:%M:%S"), AGORA.strftime("%Y-%m-%d %H:%M:%S")),
                )
                self.candidato(con, 10, 7, self.TEXTO)
                con.execute("UPDATE candidatos_alerta SET preco_final=10.0, score=90.0")
                con.commit()
                a1 = _enfileirar(
                    con, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                    origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2),
                )
                aba = aba_padrao()
                orig_enf = outbox.enfileirar
                retornos = []
                ciclo_drenou = []
                chamadas_canal = [0]

                def canal_ocupado(_t):
                    chamadas_canal[0] += 1
                    return envio.resultado(envio.POSSE, "ocupada")

                def drenar_como_ciclo_b():
                    """Exatamente como radar/ciclo.py executa a drenagem da fila (revalidar=None)."""
                    def b(cb):
                        res = outbox.drenar(cb, rr.enviar_whatsapp, agora_dt=AGORA, alertas_ligados=alertas.ligados_agora)
                        ciclo_drenou.extend(res)

                    r8._em_outra_conexao(b)

                def wrapped(c_arg, texto_arg, *a, **kw):
                    if com_descarte:
                        drenar_como_ciclo_b()
                    ret = orig_enf(c_arg, texto_arg, *a, **kw)
                    retornos.append(ret)
                    return ret

                with self.canal(aba), \
                        mock.patch.object(ranking, "carregar_regras", side_effect=lambda *a, **k: regras), \
                        mock.patch.object(varredura, "revalidar_oferta", return_value=(True, "ativa")), \
                        mock.patch.object(outbox, "enfileirar", wrapped):
                    rc = varredura.executar(
                        coletores={"fake": lambda _c: []}, fontes_cfg={}, agora=AGORA, enviar_fn=canal_ocupado,
                    )
                    depois = self.fase("depois", con, aba)
                    # 10 minutos depois, com a oferta ja inativa, executa drenagem de retomada
                    agora_mais_10 = AGORA + dt.timedelta(minutes=10)
                    outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_mais_10, revalidar=_inativa)
                    retomada = self.fase("retomada", con, aba)

                self.assertEqual(rc, 0)
                self.assertGreaterEqual(chamadas_canal[0], 1)
                self.assertEqual(depois["disparos"], 0, depois)
                self.assertEqual(retomada["disparos"], 0, retomada)
                if com_descarte:
                    self.assertEqual(retornos, [0], (retornos, ciclo_drenou, depois))
                    self.assertEqual(depois["fila"], {a1: DESCARTE_REV}, depois)
                    self.assertEqual(retomada["fila"], {a1: DESCARTE_REV}, retomada)
                else:
                    self.assertEqual(depois["fila"], {a1: None}, depois)
                    self.assertEqual(retomada["fila"], {a1: DESCARTE_REV}, retomada)

    def test_falha_comum_sem_descarte_e_com_descarte_anterior_continua_indo_para_fila(self):
        con = self.banco()
        self.limpar_tudo(con)
        self.candidato(con, 10, 7, self.TEXTO)
        # Ja existe um descarte ANTERIOR ao inicio desta chamada
        a_ant = _enfileirar(con, self.TEXTO, "[tempo_esgotado] antigo", entrega="alerta:7:antigo", tipo="alerta",
                            origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=3))
        con.execute("UPDATE outbox SET desfecho=? WHERE id=?", (DESCARTE_REV, a_ant))
        con.commit()
        with self.canal(aba_padrao()):
            self.candidato_via_prioridade(con, 10, lambda _t: envio.resultado(envio.POSSE, "ocupada"))
        fila = self.outro_ve()
        self.assertEqual(len(fila), 2, fila)
        self.assertEqual(fila[a_ant], DESCARTE_REV)
        novo_id = next(i for i in fila if i != a_ant)
        self.assertIsNone(fila[novo_id])

        # Rota direta da varredura com falha comum sem descarte
        con2 = self.banco()
        self.limpar_tudo(con2)
        regras, of, agora_t = self._preparar_rota_direta(con2)
        with self.canal(aba_padrao()):
            r = varredura.processar_oferta(
                con2, of, varredura.catalogo.carregar(), regras,
                lambda _t: envio.resultado(envio.POSSE, "ocupada"), agora_t,
            )
        self.assertTrue(r["acao"].startswith("falha"), r["acao"])
        self.assertEqual(list(self.outro_ve().values()), [None])

    def test_incerto_apos_descarte_no_intervalo_continua_registrado(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                aba = aba_padrao()
                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    a1 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                                     origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2))
                    patch_enf, retornos = self._interceptar_enfileirar(lambda: self._descartar_existente(DESCARTE_REV))
                    with self.canal(aba), patch_enf:
                        self.candidato_via_prioridade(con, 10, lambda _t: envio.resultado(envio.INCERTO, "timeout apos enter"))
                    self.assertEqual(len(retornos), 1)
                    self.assertGreater(retornos[0], 0)
                    self.assertEqual(self.outro_ve(), {a1: DESCARTE_REV, retornos[0]: envio.DESFECHO_INCERTO})
                    # Caso sem linha previa na chave K (descarte em equivalente): linha [incerto] e criada!
                    con.execute("DELETE FROM outbox")
                    con.commit()
                    patch_enf2, retornos2 = self._interceptar_enfileirar(lambda: self._incluir_e_descartar(self.kv(), DESCARTE_REV))
                    with self.canal(aba), patch_enf2:
                        self.candidato_via_prioridade(con, 10, lambda _t: envio.resultado(envio.INCERTO, "timeout apos enter"))
                    self.assertEqual(len(retornos2), 1)
                    self.assertGreater(retornos2[0], 0)
                    self.assertIn(envio.DESFECHO_INCERTO, self.outro_ve().values(), self.outro_ve())
                else:
                    regras, of, agora_t = self._preparar_rota_direta(con)
                    orig_enf = outbox.enfileirar
                    retornos = []

                    def wrapped(c_arg, texto_arg, *a, **kw):
                        def b(cb):
                            _enfileirar_real(cb, texto_arg, "[tempo_esgotado] x", entrega="candidato:99", tipo="alerta",
                                             origem="radar-alerta", oferta_id=kw.get("oferta_id"), agora_dt=agora_t - dt.timedelta(hours=2))
                            outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao"), agora_dt=agora_t, revalidar=_inativa)

                        r8._em_outra_conexao(b)
                        r = orig_enf(c_arg, texto_arg, *a, **kw)
                        retornos.append(r)
                        return r

                    with self.canal(aba), mock.patch.object(outbox, "enfileirar", wrapped):
                        varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras,
                            lambda _t: envio.resultado(envio.INCERTO, "timeout apos enter"), agora_t,
                        )
                    self.assertEqual(len(retornos), 1)
                    self.assertGreater(retornos[0], 0)
                    self.assertIn(envio.DESFECHO_INCERTO, self.outro_ve().values(), self.outro_ve())

    def test_enfileirar_serializado_pela_trava_do_descarte(self):
        con = self.banco()
        self.limpar_tudo(con)
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                         origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2))
        ref = outbox.referencia_entrega(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta",
                                        entrega=K, oferta_id=7)
        entrou = threading.Event()
        res = []

        def worker():
            cb = db.abrir()
            try:
                entrou.set()
                res.append(outbox.enfileirar(cb, self.TEXTO, "radar-alerta", "[posse_ocupada] x", tipo="alerta",
                                             oferta_id=7, agora_dt=AGORA, entrega=K, referencia=ref))
            finally:
                cb.close()

        with envio.exclusao_estado():
            th = threading.Thread(target=worker)
            th.start()
            self.assertTrue(entrou.wait(2.0))
            threading.Event().wait(0.1)
            self.assertEqual(res, [])  # bloqueado pela trava de estado!
            outbox.descartar_alertas(con, "sob mesma trava")
        th.join(5.0)
        self.assertEqual(res, [0])
        self.assertEqual(self.outro_ve(), {a1: DESCARTE_OFF})


# ============================================================================ 3. origem pela cadeia de copias (R6 real)
class OrigemCadeiaLimiteTentativaTest(Base10):
    TESTEMUNHAS = (envio.ARQ_PENDENTES, envio.ARQ_DIARIO, envio.ARQ_SOMBRA)
    _so = r8.OrigemEmCopiaAntigaTest._so
    _identidade = r8.OrigemEmCopiaAntigaTest._identidade

    @classmethod
    def setUpClass(cls):
        cls.r6_envio = _carregar_envio_r6()

    def _gravar_r6(self, seq_passos, copiar_para=None, *, ent_h=None):
        """Grava exatamente via funcoes reais da S02-R6 (7df4938)."""
        eh = self.ent_h() if ent_h is None else ent_h
        r6 = self.r6_envio
        base_kw = {"alvo_h": envio.hash_id(LID), "hash_texto": eh, "ent_h": eh, "conta_h": CONTA_H}
        with mock.patch.object(r6, "_dir", side_effect=envio._dir):
            for ch, estado, extra in seq_passos:
                r6.marcar(ch, estado, **base_kw, **extra)
            if copiar_para:
                destino, origem = copiar_para
                self.assertTrue(r6.herdar(destino, origem, eh))

    def _par(self):
        return self._identidade(K), self._identidade(self.kv())

    def test_r6_tentativa_e_abortado_nao_vazam_origem_para_copia(self):
        casos = [
            ("abortado_e_tentativa", [
                (K, "incerto", {"via": "fila_antiga", "item_fila": 10}),
                (K, "abortado", {"motivo": "recusado"}),
                (K, "tentativa", {"motivo": "nova"}),
                (K, "incerto", {"motivo": "sem resposta"}),
            ]),
            ("so_abortado", [
                (K, "incerto", {"via": "fila_antiga", "item_fila": 10}),
                (K, "abortado", {"motivo": "recusado"}),
                (K, "incerto", {"motivo": "nova"}),
            ]),
            ("so_tentativa", [
                (K, "incerto", {"via": "fila_antiga", "item_fila": 10}),
                (K, "tentativa", {"motivo": "nova"}),
                (K, "incerto", {"motivo": "sem resposta"}),
            ]),
        ]
        for nome, passos in casos:
            for testemunha in (None, *self.TESTEMUNHAS):
                with self.subTest(caso=nome, testemunha=testemunha or "todas"):
                    con = self.banco()
                    self.limpar_tudo(con)
                    self.candidato(con, 10, 7, self.TEXTO)
                    self._gravar_r6(passos, copiar_para=(self.kv(), K))

                    antes = (self._par(), self.fase("antes", con)["provas"])
                    self.assertEqual(antes, ((f"chave:{K}", f"chave:{K}"), 1), nome)

                    envio._compactar()
                    if testemunha is not None:
                        self._so(testemunha)

                    depois = (self._par(), self.fase("depois", con)["provas"])
                    self.assertEqual(depois, ((f"chave:{K}", f"chave:{K}"), 1), (nome, testemunha, depois))

                    for ch in (K, self.kv()):
                        envio.marcar(ch, "incerto", motivo="relido")
                    retomada = (self._par(), self.fase("retomada", con)["provas"])
                    self.assertEqual(retomada, ((f"chave:{K}", f"chave:{K}"), 1), (nome, testemunha, retomada))

                    # Verifica que a entrega segue bloqueada como incerta e com 0 disparos
                    aba = aba_padrao()
                    with self.canal(aba):
                        ok, info = outbox.entregar(con, rr.enviar_whatsapp, texto=self.TEXTO,
                                                   origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7)
                    self.assertEqual((ok, aba.disparos()), (False, 0), info)
                    self.assertTrue(envio.pendente(self.kv()))

    def test_cadeia_tres_elos_com_limite_no_elo_intermediario(self):
        raiz, meio, copia = "outbox:10", K, self.kv()
        for testemunha in (None, *self.TESTEMUNHAS):
            with self.subTest(testemunha=testemunha or "todas"):
                con = self.banco()
                self.limpar_tudo(con)
                self.candidato(con, 10, 7, self.TEXTO)
                self._gravar_r6([
                    (raiz, "incerto", {"via": "fila_antiga", "item_fila": 10}),
                    (meio, "incerto", {"via": "herdado", "herdado_de": raiz}),
                    (meio, "abortado", {"motivo": "recusado"}),
                    (meio, "tentativa", {"motivo": "nova"}),
                    (meio, "incerto", {"motivo": "sem resposta"}),
                ], copiar_para=(copia, meio))
                self.assertEqual(self._identidade(copia), f"chave:{meio}")
                envio._compactar()
                if testemunha is not None:
                    self._so(testemunha)
                self.assertEqual(self._identidade(copia), f"chave:{meio}")
                self.assertEqual(self.fase("depois", con)["provas"], 1)

    def test_r6_sem_limite_preserva_item_10_e_nova_msg_prevalece(self):
        # Caso legitimo gravado pela 7df4938 sem abortado/tentativa
        for testemunha in (None, *self.TESTEMUNHAS):
            with self.subTest(caso="legitimo", testemunha=testemunha or "todas"):
                con = self.banco()
                self.limpar_tudo(con)
                self.candidato(con, 10, 7, self.TEXTO)
                self._gravar_r6([
                    (K, "incerto", {"via": "fila_antiga", "item_fila": 10}),
                ], copiar_para=(self.kv(), K))
                self.assertEqual((self._par(), self.fase("antes", con)["provas"]), (("item:10", "item:10"), 1))
                envio._compactar()
                if testemunha is not None:
                    self._so(testemunha)
                self.assertEqual((self._par(), self.fase("depois", con)["provas"]), (("item:10", "item:10"), 1))
                for ch in (K, self.kv()):
                    envio.marcar(ch, "incerto", motivo="relido")
                self.assertEqual((self._par(), self.fase("retomada", con)["provas"]), (("item:10", "item:10"), 1))

        # Nova tentativa com msg propria apos abortado resolve para msg nova
        for testemunha in (None, *self.TESTEMUNHAS):
            with self.subTest(caso="nova_msg", testemunha=testemunha or "todas"):
                con = self.banco()
                self.limpar_tudo(con)
                self.candidato(con, 10, 7, self.TEXTO)
                self._gravar_r6([
                    (K, "incerto", {"via": "fila_antiga", "item_fila": 10}),
                    (K, "abortado", {"motivo": "recusado"}),
                    (K, "tentativa", {"msg": "3EB0R10NEW"}),
                    (K, "incerto", {"motivo": "sem resposta"}),
                ], copiar_para=(self.kv(), K))
                envio._compactar()
                if testemunha is not None:
                    self._so(testemunha)
                self.assertEqual(self._par(), ("msg:3EB0R10NEW", "msg:3EB0R10NEW"))

    def test_elo_ausente_e_somente_abortado_continuam_sem_origem(self):
        self._gravar_r6([
            ("orfa", "incerto", {"herdado_de": "sumiu"}),
            ("so_ab", "incerto", {"via": "fila_antiga", "item_fila": 10}),
            ("so_ab", "abortado", {"motivo": "cancelado"}),
        ])
        envio._compactar()
        for testemunha in (None, *self.TESTEMUNHAS):
            with self.subTest(testemunha=testemunha or "todas"):
                if testemunha == envio.ARQ_DIARIO:
                    regs = {r["chave"]: r for r in envio._ler_registros()}
                elif testemunha == envio.ARQ_SOMBRA:
                    regs = {r["chave"]: r for r in envio._sombra_ler()}
                elif testemunha == envio.ARQ_PENDENTES:
                    regs = {k: {**v, "chave": k} for k, v in envio._ler_pendentes().items()}
                else:
                    regs = {k: envio.situacao(k) for k in ("orfa", "so_ab")}
                if "orfa" in regs and regs["orfa"]:
                    self.assertIsNone(regs["orfa"].get("origem_prova"))
                    self.assertIsNone(regs["orfa"].get("item_fila"))
                if "so_ab" in regs and regs["so_ab"]:
                    self.assertIsNone(regs["so_ab"].get("origem_prova"))
                    self.assertIsNone(regs["so_ab"].get("item_fila"))


if __name__ == "__main__":
    unittest.main()
