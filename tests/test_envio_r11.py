"""S02-R11: regressao do achado do parecer da S02-R10 (22/12/2026).

Quando a abertura do banco para `outbox.referencia_entrega` falha em `prioridade._entregar`
ou na rota direta de `varredura.processar_oferta`:
1. Falha unica (passageira), sem descarte: nada e disparado sem fotografia inicial, mas o
   alerta vai para a fila e sai na retomada (nas duas rotas). Inclui item aberto pre-existente
   e descarte de outra oferta/outro texto no intervalo.
2. Falha unica (passageira), com descarte no intervalo: nada e disparado e nenhuma linha e
   recriada (item pre-existente, item incluido em chave equivalente ou legada, e kill switch).
3. Falha persistente do banco: nada e disparado, fila continua vazia, e a falha de
   enfileiramento fica visivel (`alerta_na_fila_erro`, stdout `[fila] falha ao enfileirar alerta`,
   e `fila_erro: OperationalError` em `candidatos_alerta.motivo` / `resumo["acao"]` / `alertas.detalhe`).
4. `[incerto]` continua registrado nas duas rotas, inclusive com descarte no intervalo.

Tudo simulado em pasta temporaria: pagina, transporte, posse, relogio e banco sintetico.
Sem WhatsApp real, CDP, auxiliar real ou base oficial.
"""

import datetime as dt
import sqlite3
import unittest
from unittest import mock

from radar import db, envio, latencia, outbox, varredura
from scripts import rastrear_robos_bf as rr
from tests import test_envio_r8 as r8
from tests import test_envio_r10 as r10
from tests.test_envio_r2 import _enfileirar
from tests.test_envio_r3 import AGORA
from tests.test_envio_seguro import aba_padrao

ERRO_ABERTURA = "unable to open database file"
DESCARTE_REV = r10.DESCARTE_REV
DESCARTE_OFF = r10.DESCARTE_OFF
K = r10.K


def _patch_conectar_falha_unica():
    orig = db._conectar
    chamadas = [0]

    def fake(caminho, *args, **kwargs):
        chamadas[0] += 1
        if chamadas[0] == 1:
            raise sqlite3.OperationalError(ERRO_ABERTURA)
        return orig(caminho, *args, **kwargs)

    return mock.patch.object(db, "_conectar", side_effect=fake), chamadas


def _patch_conectar_persistente():
    chamadas = [0]

    def fake(_caminho, *_args, **_kwargs):
        chamadas[0] += 1
        raise sqlite3.OperationalError(ERRO_ABERTURA)

    return mock.patch.object(db, "_conectar", side_effect=fake), chamadas


class ReferenciaFalhaBancoTest(r10.Base10):
    def _interceptar_enfileirar(self, acao_antes=None):
        orig = outbox.enfileirar
        retornos = []

        def wrapped(*args, **kwargs):
            if acao_antes is not None:
                acao_antes()
            ret = orig(*args, **kwargs)
            retornos.append(ret)
            return ret

        return mock.patch.object(outbox, "enfileirar", wrapped), retornos

    def _preparar_direta_limpa(self, con):
        self.limpar_tudo(con)
        con.execute("DELETE FROM observacoes")
        con.execute("DELETE FROM alertas")
        con.execute("DELETE FROM ofertas")
        con.commit()
        return self._preparar_rota_direta(con)

    def _limpar_latencia(self):
        arq = latencia.caminhos.radar_dir() / latencia.ARQ
        if arq.exists():
            arq.unlink()

    def _eventos_latencia(self, *nomes):
        evs = latencia.ler(24.0)
        if not nomes:
            return evs
        return [e for e in evs if e.get("evento") in nomes]

    def _provas_reais(self, con, outbox_id=None):
        """Conta provas distintas no diario para todas as chaves existentes no outbox (e equivalentes da prioridade)."""
        chaves = set()
        if outbox_id is not None:
            row = con.execute("SELECT entrega FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            if row and row["entrega"]:
                chaves.add(row["entrega"])
        for row in con.execute("SELECT entrega FROM outbox WHERE entrega IS NOT NULL").fetchall():
            chaves.add(row["entrega"])
        chaves.update((K, self.kv()))
        provas = set()
        for ch in chaves:
            reg = envio.situacao(ch)
            if reg and reg.get("estado") in (envio.PENDENTE | envio.CONFIRMADOS):
                ident = reg.get("origem_prova") or (f"msg:{reg['msg']}" if reg.get("msg") else f"chave:{ch}")
                provas.add(ident)
        return len(provas)

    # ------------------------------------------------------------------ 1. falha unica sem descarte
    def test_falha_unica_sem_descarte_nao_perde_alerta(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                self._limpar_latencia()
                aba = aba_padrao()
                chamadas_canal = [0]

                def canal_espio(_t):
                    chamadas_canal[0] += 1
                    return True, "[confirmado] nao deveria ser chamado sem referencia"

                patch_con, n_con = _patch_conectar_falha_unica()
                patch_enf, ret_enf = self._interceptar_enfileirar()

                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    antes = self.fase("antes", con, aba)
                    self.assertEqual(antes["fila"], {})
                    with self.canal(aba), patch_con, patch_enf:
                        estado, motivo = self.candidato_via_prioridade(con, 10, canal_espio)
                    depois = self.fase("depois", con, aba)
                    provas_depois = self._provas_reais(con, ret_enf[0] if ret_enf else None)
                    eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertEqual(estado, "falha_envio", motivo)
                else:
                    regras, of, agora_t = self._preparar_direta_limpa(con)
                    antes = self.fase("antes", con, aba)
                    self.assertEqual(antes["fila"], {})
                    with self.canal(aba), patch_con, patch_enf:
                        res = varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras, canal_espio, agora_t,
                        )
                    depois = self.fase("depois", con, aba)
                    provas_depois = self._provas_reais(con, ret_enf[0] if ret_enf else None)
                    eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertTrue(res["acao"].startswith("falha"), res)

                self.assertGreaterEqual(n_con[0], 2)
                self.assertEqual(chamadas_canal[0], 0)
                self.assertEqual(len(ret_enf), 1)
                self.assertGreater(ret_enf[0], 0)
                self.assertEqual((depois["disparos"], provas_depois), (0, 0), depois)
                self.assertEqual(depois["fila"], {ret_enf[0]: None}, depois)
                self.assertEqual([e["evento"] for e in eventos], ["alerta_na_fila"], eventos)
                self.assertEqual((retomada["disparos"], self._provas_reais(con, ret_enf[0])), (1, 1), retomada)
                self.assertEqual(retomada["fila"], {ret_enf[0]: "enviado"}, retomada)

    def test_falha_unica_sem_descarte_com_item_aberto_pre_existente(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                self._limpar_latencia()
                aba = aba_padrao()
                chamadas_canal = [0]

                def canal_espio(_t):
                    chamadas_canal[0] += 1
                    return True, "[confirmado] nao deve disparar"

                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    a1 = _enfileirar(
                        con, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                        origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(minutes=2),
                    )
                    patch_con, _ = _patch_conectar_falha_unica()
                    patch_enf, ret_enf = self._interceptar_enfileirar()
                    with self.canal(aba), patch_con, patch_enf:
                        estado, _ = self.candidato_via_prioridade(con, 10, canal_espio)
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertEqual(estado, "falha_envio")
                else:
                    regras, of, agora_t = self._preparar_direta_limpa(con)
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
                        origem="radar-alerta", oferta_id=oid_alvo, agora_dt=agora_t - dt.timedelta(minutes=2),
                    )
                    patch_con, _ = _patch_conectar_falha_unica()
                    patch_enf, ret_enf = self._interceptar_enfileirar()
                    with self.canal(aba), patch_con, patch_enf:
                        res = varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras, canal_espio, agora_t,
                        )
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertTrue(res["acao"].startswith("falha"), res)

                self.assertEqual(chamadas_canal[0], 0)
                self.assertEqual(ret_enf, [a1])
                self.assertEqual(depois["fila"], {a1: None}, depois)
                self.assertEqual((retomada["disparos"], self._provas_reais(con, a1)), (1, 1), retomada)
                self.assertEqual(retomada["fila"], {a1: "enviado"}, retomada)

    def test_falha_unica_com_descarte_de_outra_oferta_no_intervalo_nao_bloqueia(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                self._limpar_latencia()
                aba = aba_padrao()
                chamadas_canal = [0]

                def canal_espio(_t):
                    chamadas_canal[0] += 1
                    return True, "[confirmado] nao deve disparar"

                def descartar_outra(agora_ref):
                    def b(cb):
                        oid_outro = r10._enfileirar_real(
                            cb, "OUTRA OFERTA DIFERENTE", "[tempo_esgotado] x",
                            entrega="alerta:999:outra", tipo="alerta", origem="radar-alerta",
                            oferta_id=999, agora_dt=agora_ref - dt.timedelta(hours=2),
                        )
                        outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao"),
                                      agora_dt=agora_ref, revalidar=r10._inativa)
                        return oid_outro
                    return r8._em_outra_conexao(b)

                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    patch_con, _ = _patch_conectar_falha_unica()
                    patch_enf, ret_enf = self._interceptar_enfileirar(lambda: descartar_outra(AGORA))
                    with self.canal(aba), patch_con, patch_enf:
                        estado, _ = self.candidato_via_prioridade(con, 10, canal_espio)
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertEqual(estado, "falha_envio")
                else:
                    regras, of, agora_t = self._preparar_direta_limpa(con)
                    patch_con, _ = _patch_conectar_falha_unica()
                    patch_enf, ret_enf = self._interceptar_enfileirar(lambda: descartar_outra(agora_t))
                    with self.canal(aba), patch_con, patch_enf:
                        res = varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras, canal_espio, agora_t,
                        )
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertTrue(res["acao"].startswith("falha"), res)

                self.assertEqual(chamadas_canal[0], 0)
                self.assertEqual(len(ret_enf), 1)
                self.assertGreater(ret_enf[0], 0)
                self.assertEqual(depois["fila"][ret_enf[0]], None, depois)
                self.assertIn(DESCARTE_REV, depois["fila"].values(), depois)
                self.assertEqual((retomada["disparos"], self._provas_reais(con, ret_enf[0])), (1, 1), retomada)
                self.assertEqual(retomada["fila"][ret_enf[0]], "enviado", retomada)

    # ------------------------------------------------------------------ 2. falha unica com descarte no intervalo
    def test_falha_unica_com_descarte_no_intervalo_nao_recria_linha(self):
        for rota in ("prioridade", "direta"):
            for desfecho in (DESCARTE_REV, DESCARTE_OFF):
                for pre_existente in (True, False):
                    with self.subTest(rota=rota, desfecho=desfecho, pre_existente=pre_existente):
                        con = self.banco()
                        self.limpar_tudo(con)
                        self._limpar_latencia()
                        aba = aba_padrao()
                        chamadas_canal = [0]

                        def canal_espio(_t):
                            chamadas_canal[0] += 1
                            return True, "[confirmado] nao deve disparar"

                        if rota == "prioridade":
                            self.candidato(con, 10, 7, self.TEXTO)
                            a1 = None
                            if pre_existente:
                                a1 = _enfileirar(
                                    con, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                                    origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2),
                                )

                            def descartar(pre=pre_existente, desf=desfecho):
                                if pre:
                                    self._descartar_existente(desf)
                                else:
                                    self._incluir_e_descartar(self.kv(), desf)

                            patch_con, _ = _patch_conectar_falha_unica()
                            patch_enf, ret_enf = self._interceptar_enfileirar(descartar)
                            with self.canal(aba), patch_con, patch_enf:
                                estado, _ = self.candidato_via_prioridade(con, 10, canal_espio)
                            depois = self.fase("depois", con, aba)
                            eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                            with self.canal(aba):
                                outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5), revalidar=r10._inativa)
                            retomada = self.fase("retomada", con, aba)
                            self.assertEqual(estado, "falha_envio")
                        else:
                            regras, of, agora_t = self._preparar_direta_limpa(con)
                            a1 = None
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
                                self._limpar_latencia()

                            orig_enf = outbox.enfileirar
                            ret_enf = []

                            def wrapped(c_arg, texto_arg, *a, pre=pre_existente, desf=desfecho, **kw):
                                def b(cb):
                                    if not pre:
                                        r10._enfileirar_real(
                                            cb, texto_arg, "[tempo_esgotado] x",
                                            entrega="candidato:99", tipo="alerta",
                                            origem="radar-alerta", oferta_id=kw.get("oferta_id"),
                                            agora_dt=agora_t - dt.timedelta(hours=2),
                                        )
                                    if desf == DESCARTE_REV:
                                        outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao"),
                                                      agora_dt=agora_t, revalidar=r10._inativa)
                                    else:
                                        outbox.descartar_alertas(cb, "desligado na espera")

                                r8._em_outra_conexao(b)
                                ret = orig_enf(c_arg, texto_arg, *a, **kw)
                                ret_enf.append(ret)
                                return ret

                            patch_con, _ = _patch_conectar_falha_unica()
                            with self.canal(aba), patch_con, mock.patch.object(outbox, "enfileirar", wrapped):
                                res = varredura.processar_oferta(
                                    con, of, varredura.catalogo.carregar(), regras, canal_espio, agora_t,
                                )
                            depois = self.fase("depois", con, aba)
                            eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                            with self.canal(aba):
                                outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5), revalidar=r10._inativa)
                            retomada = self.fase("retomada", con, aba)
                            self.assertTrue(res["acao"].startswith("falha"), res)

                        self.assertEqual(chamadas_canal[0], 0)
                        self.assertEqual(ret_enf, [0], (depois, eventos))
                        self.assertEqual((depois["disparos"], depois["provas"]), (0, 0), depois)
                        self.assertEqual(list(depois["fila"].values()), [desfecho], depois)
                        if pre_existente:
                            self.assertEqual(depois["fila"], {a1: desfecho}, depois)
                        self.assertEqual(eventos, [], eventos)
                        self.assertEqual((retomada["disparos"], retomada["provas"]), (0, 0), retomada)
                        self.assertEqual(retomada["fila"], depois["fila"], retomada)

    def test_falha_unica_com_descarte_legado_no_intervalo_nao_recria_linha(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                self._limpar_latencia()
                aba = aba_padrao()
                chamadas_canal = [0]

                def canal_espio(_t):
                    chamadas_canal[0] += 1
                    return True, "[confirmado] nao deve disparar"

                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    patch_con, _ = _patch_conectar_falha_unica()
                    patch_enf, ret_enf = self._interceptar_enfileirar(
                        lambda: self._incluir_e_descartar(None, DESCARTE_REV, legado=True)
                    )
                    with self.canal(aba), patch_con, patch_enf:
                        self.candidato_via_prioridade(con, 10, canal_espio)
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5), revalidar=r10._inativa)
                    retomada = self.fase("retomada", con, aba)
                else:
                    regras, of, agora_t = self._preparar_direta_limpa(con)
                    orig_enf = outbox.enfileirar
                    ret_enf = []

                    def wrapped(c_arg, texto_arg, *a, **kw):
                        def b(cb):
                            r10._enfileirar_real(
                                cb, texto_arg, "[tempo_esgotado] x",
                                entrega=None, tipo="alerta", origem="radar-alerta",
                                oferta_id=kw.get("oferta_id"), agora_dt=agora_t - dt.timedelta(hours=2),
                            )
                            outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao"),
                                          agora_dt=agora_t, revalidar=r10._inativa)

                        r8._em_outra_conexao(b)
                        ret = orig_enf(c_arg, texto_arg, *a, **kw)
                        ret_enf.append(ret)
                        return ret

                    patch_con, _ = _patch_conectar_falha_unica()
                    with self.canal(aba), patch_con, mock.patch.object(outbox, "enfileirar", wrapped):
                        varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras, canal_espio, agora_t,
                        )
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5), revalidar=r10._inativa)
                    retomada = self.fase("retomada", con, aba)

                self.assertEqual(chamadas_canal[0], 0)
                self.assertEqual(ret_enf, [0], depois)
                self.assertEqual(list(depois["fila"].values()), [DESCARTE_REV], depois)
                self.assertEqual((retomada["disparos"], retomada["fila"]), (0, depois["fila"]), retomada)

    def test_falha_unica_com_kill_switch_no_intervalo_nao_cria_linha(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                self._limpar_latencia()
                aba = aba_padrao()
                ligado = [True]
                chamadas_canal = [0]

                def canal_espio(_t):
                    chamadas_canal[0] += 1
                    return True, "[confirmado] nao deve disparar"

                def desligar():
                    ligado[0] = False

                patch_con, _ = _patch_conectar_falha_unica()
                patch_enf, ret_enf = self._interceptar_enfileirar(desligar)
                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    with self.canal(aba), patch_con, patch_enf:
                        from radar import prioridade
                        prioridade.despachar(
                            con, r10.LIGADO, canal_espio, agora=AGORA,
                            revalidar=r10._ativa, alertas_ligados=lambda: ligado[0],
                        )
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5),
                                      revalidar=r10._ativa, alertas_ligados=lambda: ligado[0])
                    retomada = self.fase("retomada", con, aba)
                else:
                    regras, of, agora_t = self._preparar_direta_limpa(con)
                    with self.canal(aba), patch_con, patch_enf:
                        varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras, canal_espio, agora_t,
                            alertas_ligados=lambda: ligado[0],
                        )
                    depois = self.fase("depois", con, aba)
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5),
                                      revalidar=r10._ativa, alertas_ligados=lambda: ligado[0])
                    retomada = self.fase("retomada", con, aba)

                self.assertEqual(chamadas_canal[0], 0)
                self.assertEqual(ret_enf, [0], depois)
                self.assertEqual(depois["fila"], {}, depois)
                self.assertEqual(self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro"), [])
                self.assertEqual((retomada["disparos"], retomada["fila"]), (0, {}), retomada)

    # ------------------------------------------------------------------ 3. falha persistente do banco
    def test_falha_persistente_registra_erro_visivel_sem_fingir_fila(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                self._limpar_latencia()
                aba = aba_padrao()
                chamadas_canal = [0]
                impresso = []

                def capturar_print(*a, **k):
                    impresso.append(" ".join(map(str, a)))

                def canal_espio(_t):
                    chamadas_canal[0] += 1
                    return True, "[confirmado] nao deve disparar"

                patch_con, n_con = _patch_conectar_persistente()

                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    with self.canal(aba), patch_con, mock.patch("builtins.print", side_effect=capturar_print):
                        estado, motivo = self.candidato_via_prioridade(con, 10, canal_espio)
                    depois = self.fase("depois", con, aba)
                    alerta_row = con.execute("SELECT modo, detalhe FROM alertas ORDER BY id DESC LIMIT 1").fetchone()
                    eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertEqual(estado, "falha_envio", motivo)
                    self.assertIn("fila_erro: OperationalError", motivo)
                else:
                    regras, of, agora_t = self._preparar_direta_limpa(con)
                    with self.canal(aba), patch_con, mock.patch("builtins.print", side_effect=capturar_print):
                        res = varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras, canal_espio, agora_t,
                        )
                    depois = self.fase("depois", con, aba)
                    alerta_row = con.execute("SELECT modo, detalhe FROM alertas ORDER BY id DESC LIMIT 1").fetchone()
                    eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertTrue(res["acao"].startswith("falha"), res)
                    self.assertIn("fila_erro: OperationalError", res["acao"])

                self.assertGreaterEqual(n_con[0], 2)
                self.assertEqual(chamadas_canal[0], 0)
                self.assertEqual((depois["disparos"], depois["provas"]), (0, 0), depois)
                self.assertEqual(depois["fila"], {}, depois)
                self.assertEqual([e["evento"] for e in eventos], ["alerta_na_fila_erro"], eventos)
                self.assertIn("OperationalError", str(eventos[0].get("motivo")), eventos)
                self.assertIn("[fila] falha ao enfileirar alerta (OperationalError)", "\n".join(impresso))
                self.assertIsNotNone(alerta_row)
                self.assertEqual(alerta_row["modo"], "falha")
                self.assertIn("fila_erro: OperationalError", alerta_row["detalhe"])
                self.assertEqual((retomada["disparos"], retomada["fila"]), (0, {}), retomada)

    # ------------------------------------------------------------------ 4. [incerto] continua registrado
    def test_incerto_continua_registrado_apos_descarte_no_intervalo(self):
        for rota in ("prioridade", "direta"):
            with self.subTest(rota=rota):
                con = self.banco()
                self.limpar_tudo(con)
                self._limpar_latencia()
                aba = aba_padrao()
                if rota == "prioridade":
                    self.candidato(con, 10, 7, self.TEXTO)
                    a1 = _enfileirar(
                        con, self.TEXTO, "[tempo_esgotado] x", entrega=K, tipo="alerta",
                        origem="radar-alerta", oferta_id=7, agora_dt=AGORA - dt.timedelta(hours=2),
                    )
                    patch_enf, ret_enf = self._interceptar_enfileirar(lambda: self._descartar_existente(DESCARTE_REV))
                    with self.canal(aba), patch_enf:
                        self.candidato_via_prioridade(con, 10, lambda _t: envio.resultado(envio.INCERTO, "timeout apos enter"))
                    depois = self.fase("depois", con, aba)
                    eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertEqual(len(ret_enf), 1)
                    self.assertGreater(ret_enf[0], 0)
                    self.assertEqual(depois["fila"], {a1: DESCARTE_REV, ret_enf[0]: envio.DESFECHO_INCERTO}, depois)
                    self.assertEqual([e["evento"] for e in eventos], ["alerta_na_fila"], eventos)
                    self.assertEqual((retomada["disparos"], retomada["fila"]), (0, depois["fila"]), retomada)
                else:
                    regras, of, agora_t = self._preparar_direta_limpa(con)
                    orig_enf = outbox.enfileirar
                    ret_enf = []

                    def wrapped(c_arg, texto_arg, *a, **kw):
                        def b(cb):
                            r10._enfileirar_real(
                                cb, texto_arg, "[tempo_esgotado] x",
                                entrega="candidato:99", tipo="alerta",
                                origem="radar-alerta", oferta_id=kw.get("oferta_id"),
                                agora_dt=agora_t - dt.timedelta(hours=2),
                            )
                            outbox.drenar(cb, lambda _t: (False, "[falha_antes_envio] nao"),
                                          agora_dt=agora_t, revalidar=r10._inativa)

                        r8._em_outra_conexao(b)
                        ret = orig_enf(c_arg, texto_arg, *a, **kw)
                        ret_enf.append(ret)
                        return ret

                    with self.canal(aba), mock.patch.object(outbox, "enfileirar", wrapped):
                        varredura.processar_oferta(
                            con, of, varredura.catalogo.carregar(), regras,
                            lambda _t: envio.resultado(envio.INCERTO, "timeout apos enter"), agora_t,
                        )
                    depois = self.fase("depois", con, aba)
                    eventos = self._eventos_latencia("alerta_na_fila", "alerta_na_fila_erro")
                    with self.canal(aba):
                        outbox.drenar(con, rr.enviar_whatsapp, agora_dt=agora_t + dt.timedelta(minutes=5), revalidar=r10._ativa)
                    retomada = self.fase("retomada", con, aba)
                    self.assertEqual(len(ret_enf), 1)
                    self.assertGreater(ret_enf[0], 0)
                    self.assertEqual(depois["fila"][ret_enf[0]], envio.DESFECHO_INCERTO, depois)
                    self.assertIn(DESCARTE_REV, depois["fila"].values(), depois)
                    self.assertEqual([e["evento"] for e in eventos], ["alerta_na_fila"], eventos)
                    self.assertEqual((retomada["disparos"], retomada["fila"]), (0, depois["fila"]), retomada)


if __name__ == "__main__":
    unittest.main()
