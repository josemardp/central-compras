"""S02-R7: regressao dos cinco impedimentos da revisao independente da S02-R6 (I1 a I5),
cobertura das cinco mutacoes sobreviventes (counter, replacement, chain_limit, cas, no_read_existing)
e casos complementares de ACK, cadeias longas, falhas SQLite e recuperacao apos crash.

Tudo simulado em pasta temporaria: pagina, transporte, posse, relogio, home e banco sintetico.
Sem WhatsApp real, CDP, auxiliar real ou base oficial.
"""

import os
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from radar import ciclo, db, envio, outbox, prioridade
from scripts import rastrear_robos_bf as rr
from tests import test_radar_prioridade as tprio
from tests.test_envio_r2 import _enfileirar
from tests.test_envio_r3 import AGORA
from tests.test_envio_r5 import CONTA_H, _chave_rel, _msg_valida, _ref
from tests.test_envio_r6 import Base6
from tests.test_envio_seguro import LID, aba_padrao


class _ConnProxy:
    """Proxy de conexao SQLite para sincronizacao deterministica e injecao de falhas."""

    def __init__(self, con, *, on_execute=None, on_commit=None):
        self._con = con
        self._on_execute = on_execute
        self._on_commit = on_commit

    def execute(self, sql, *args):
        if self._on_execute:
            self._on_execute(sql, args)
        return self._con.execute(sql, *args)

    def commit(self):
        if self._on_commit:
            self._on_commit()
        return self._con.commit()

    def rollback(self):
        return self._con.rollback()

    def __getattr__(self, name):
        return getattr(self._con, name)


def _disparar_em_thread(fn):
    pronto = threading.Event()
    erro = []

    def worker():
        con_b = db.abrir()
        try:
            fn(con_b)
        except BaseException as exc:  # noqa: BLE001
            erro.append(exc)
        finally:
            con_b.close()
            pronto.set()

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    return th, pronto, erro


class Base7(Base6):
    def montar_aba_49h(self, chave_prova, mid="3EB0R7000001", estado="confirmado"):
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, mid)
        aba.chats[LID]["msgs"][-1]["t"] -= 49 * 3600
        if chave_prova:
            if estado == "confirmado":
                envio.marcar(chave_prova, "confirmado", **_ref(self.TEXTO, suf))
            else:
                self.incerto(chave_prova, suf)
        return aba, suf


# ============================================================================ I1: corrida entre leituras em _levantar
class CorridaLevantamentoTest(Base7):
    def test_split_read_nao_duplica_apos_48h(self):
        """I1a (SPLIT_READ): outra conexao adota legado de 49 h no meio das leituras de outbox."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.legado(con, self.TEXTO, tipo="alerta", origem="radar-alerta", oferta_id=7)
        aba, _suf = self.montar_aba_49h(f"outbox:{a1}", "3EB0I1000001")

        lancou = False
        th_info = []

        def on_exec(sql, _args):
            nonlocal lancou
            if not lancou and "FROM outbox" in sql and "SELECT" in sql:
                lancou = True
                th, pronto, err = _disparar_em_thread(
                    lambda cb: outbox.adotar_legado(
                        cb, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7
                    )
                )
                th_info.append((th, err))
                pronto.wait(0.25)

        proxy = _ConnProxy(con, on_execute=on_exec)
        with self.canal(aba):
            bloqueio = outbox.adotar_legado(
                proxy, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7
            )
            ok, info = bloqueio if bloqueio else envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.kv())
        for th, err in th_info:
            th.join(5.0)
            self.assertEqual(err, [])
        self.assertEqual((aba.disparos(), ok, envio.codigo(info)), (0, True, envio.CONFIRMADO), info)

    def test_stale_no_diario_nao_duplica_apos_48h(self):
        """I1b (STALE_NO_DIARIO): outra conexao adota apos a leitura inicial do diario em _levantar."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.legado(con, self.TEXTO, tipo="alerta", origem="radar-alerta", oferta_id=7)
        aba, _suf = self.montar_aba_49h(f"outbox:{a1}", "3EB0I1000002")

        orig_sit = envio.situacao
        lancou = False
        th_info = []

        def hook_sit(chave):
            nonlocal lancou
            res = orig_sit(chave)
            if not lancou and chave == "candidato:10" and threading.current_thread() is threading.main_thread():
                lancou = True
                th, pronto, err = _disparar_em_thread(
                    lambda cb: outbox.adotar_legado(
                        cb, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7
                    )
                )
                th_info.append((th, err))
                pronto.wait(0.25)
            return res

        with self.canal(aba):
            with mock.patch.object(envio, "situacao", side_effect=hook_sit):
                bloqueio = outbox.adotar_legado(
                    con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7
                )
            ok, info = bloqueio if bloqueio else envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.kv())
        for th, err in th_info:
            th.join(5.0)
            self.assertEqual(err, [])
        self.assertEqual((aba.disparos(), ok, envio.codigo(info)), (0, True, envio.CONFIRMADO), info)

    def test_estresse_concorrente_adocao_varias_ordens(self):
        """Duas threads disputam adocao e disparo sob diferentes ordens: zero disparos duplicados."""
        for com_prova in (True, False):
            for rep in range(4):
                with self.subTest(com_prova=com_prova, rep=rep):
                    self.limpar_diario()
                    con = self.banco()
                    con.execute("DELETE FROM outbox")
                    con.execute("DELETE FROM candidatos_alerta")
                    con.commit()
                    self.candidato(con, 10, 7, self.TEXTO)
                    a1 = self.legado(con, self.TEXTO, tipo="alerta", origem="radar-alerta", oferta_id=7)
                    aba, _suf = self.montar_aba_49h(f"outbox:{a1}" if com_prova else None, f"3EB0ST{rep:06d}")
                    barreira = threading.Barrier(2)
                    canal_lock = threading.Lock()
                    erros = []
                    chaves = [self.kv(), "candidato:10"] if rep % 2 == 0 else ["candidato:10", self.kv()]

                    def enviar_serializado(txt):
                        with canal_lock:
                            return rr.enviar_whatsapp(txt, tentativas=1)

                    def rodar(chave):
                        c_local = db.abrir()
                        try:
                            barreira.wait(timeout=3.0)
                            blq = outbox.adotar_legado(
                                c_local, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=chave, oferta_id=7
                            )
                            if not blq:
                                envio.chamar(enviar_serializado, self.TEXTO, chave)
                        except BaseException as exc:  # noqa: BLE001
                            erros.append(exc)
                        finally:
                            c_local.close()

                    with self.canal(aba):
                        t1 = threading.Thread(target=rodar, args=(chaves[0],))
                        t2 = threading.Thread(target=rodar, args=(chaves[1],))
                        t1.start()
                        t2.start()
                        t1.join(10.0)
                        t2.join(10.0)
                    self.assertFalse(t1.is_alive() or t2.is_alive())
                    self.assertEqual(erros, [])
                    self.assertEqual(aba.disparos(), 0 if com_prova else 1)


# ============================================================================ I2: prova sem msg em cadeia e fila_antiga
class ProvaSemIdCadeiaTest(Base7):
    def test_cadeia_tres_chaves_sem_msg_preserva_uma_prova_apos_reconciliacoes(self):
        """I2a (CHAIN_3_KEYS): reconciliar_incertos nao perde herdado_de e nao cria falsa ambiguidade."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.candidato(con, 11, 7, self.TEXTO)
        aba = aba_padrao()
        envio.marcar(self.kv(), "incerto", alvo_h=envio.hash_id(LID), hash_texto=self.ent_h(), ent_h=self.ent_h(), conta_h=CONTA_H)
        self.assertTrue(envio.herdar("candidato:10", self.kv(), self.ent_h()))
        self.assertTrue(envio.herdar("candidato:11", "candidato:10", self.ent_h()))

        with self.canal(aba):
            for _ in range(3):
                res = rr.reconciliar_incertos()
                self.assertEqual([r["estado"] for r in res], ["incerto", "incerto", "incerto"])
        con.close()
        con2 = db.abrir()
        try:
            lev = outbox._levantar(con2, "candidato:11", self.TEXTO, "alerta", "radar-alerta", 7)
            self.assertEqual(len(lev["provas"]), 1, lev["provas"])
            blq = outbox.adotar_legado(con2, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
            self.assertIsNone(blq)
            self.assertTrue(envio.pendente("candidato:10"))
            self.assertEqual(aba.disparos(), 0)
        finally:
            con2.close()

    def test_fila_antiga_sem_msg_preserva_item_fila_apos_reconciliacao(self):
        """I2b (FILA_ANTIGA_RECONCILIAR): reconciliar nao apaga item_fila quando adota item antigo incerto sem diario."""
        con = self.banco()
        aba = aba_padrao()
        chave = _chave_rel(self.TEXTO)
        a1 = self.legado(con, self.TEXTO, desfecho=envio.DESFECHO_INCERTO)
        self.assertIsNone(outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave))
        with self.canal(aba):
            rr.reconciliar_incertos()
            rr.reconciliar_incertos()
        st = envio.situacao(chave)
        self.assertEqual(st.get("item_fila"), a1, st)
        # Mesmo se apenas envios-pendentes.json sobreviver (sem jsonl nem sombra), a origem continua preservada
        (self.pasta() / envio.ARQ_DIARIO).unlink(missing_ok=True)
        (self.pasta() / envio.ARQ_SOMBRA).unlink(missing_ok=True)
        st_pend = envio.situacao(chave)
        self.assertEqual(st_pend.get("item_fila"), a1, st_pend)
        self.assertEqual(outbox._identidade(chave, {"estado": "incerto", "origem_prova": f"item:{a1}"}), f"item:{a1}")
        self.assertEqual(outbox._identidade(chave, {"estado": "incerto", "item_fila": a1}), f"item:{a1}")
        lev = outbox._levantar(con, chave, self.TEXTO, "relatorio", "rastreador-ares", None)
        self.assertEqual(lev["provas"], {f"item:{a1}"})
        self.assertIsNone(outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave))
        self.assertEqual(aba.disparos(), 0)

    def test_cadeia_longa_25_saltos_ciclo_e_duas_provas_distintas(self):
        """Cadeia longa (>20 saltos) e ciclo preservam seguranca; duas provas sem msg continuam ambiguas."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        envio.marcar(self.kv(), "incerto", alvo_h=envio.hash_id(LID), hash_texto=self.ent_h(), ent_h=self.ent_h(), conta_h=CONTA_H)
        cur = self.kv()
        for i in range(25):
            nxt = "candidato:10" if i == 24 else f"other:{i}"
            self.assertTrue(envio.herdar(nxt, cur, self.ent_h()))
            cur = nxt
        self.assertEqual(
            outbox._identidade("candidato:10", envio.situacao("candidato:10")),
            outbox._identidade(self.kv(), envio.situacao(self.kv())),
        )
        self.assertIsNone(outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7))

        # Ciclo direto no diario nao entra em loop infinito
        id_ciclo = outbox._identidade("c:a", {"estado": "incerto", "herdado_de": "c:a", "ent_h": self.ent_h()})
        self.assertTrue(id_ciclo.startswith("chave:"))

        # Duas provas genuinamente distintas sem msg continuam bloqueando por ambiguidade
        self.limpar_diario()
        con.execute("DELETE FROM outbox")
        con.commit()
        envio.marcar(self.kv(), "incerto", alvo_h=envio.hash_id(LID), hash_texto=self.ent_h(), ent_h=self.ent_h(), conta_h=CONTA_H)
        envio.marcar("candidato:10", "incerto", alvo_h=envio.hash_id(LID), hash_texto=self.ent_h(), ent_h=self.ent_h(), conta_h=CONTA_H)
        blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
        self.assertIsNotNone(blq)
        self.assertTrue(envio.e_incerto(blq[1]), blq)


# ============================================================================ I3: falhas SQLite e exclusao ocupada
class FalhaSqliteBloqueioTest(Base7):
    def test_erro_sqlite_em_ambiguidade_bloqueia_origem_sem_disparar(self):
        """I3a (ambig): falha SQLite em _bloquear ou commit nao retorna None e impede disparo extra."""
        for quando in ("execute", "commit"):
            with self.subTest(quando=quando):
                self.limpar_diario()
                con = self.banco()
                con.execute("DELETE FROM outbox")
                con.commit()
                a1 = self.legado(con, self.TEXTO)
                a2 = self.legado(con, self.TEXTO)
                aba, _ = self.montar_aba_49h(f"outbox:{a1}", "3EB0AM000001")
                envio.marcar(f"outbox:{a2}", "confirmado", **_ref(self.TEXTO, "3EB0AM000002"))
                chave = _chave_rel(self.TEXTO)

                def fail_exec(sql, _args):
                    if quando == "execute" and sql.startswith("UPDATE outbox"):
                        raise sqlite3.OperationalError("database is locked")

                def fail_commit():
                    if quando == "commit":
                        raise sqlite3.OperationalError("database is locked")

                proxy = _ConnProxy(con, on_execute=fail_exec, on_commit=fail_commit)
                with self.canal(aba):
                    blq = outbox.adotar_legado(proxy, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave)
                    self.assertIsNotNone(blq)
                    self.assertFalse(blq[0], blq)
                    ok, info = blq if blq else envio.chamar(rr.enviar_whatsapp, self.TEXTO, chave)
                    self.assertFalse(ok)
                    self.assertEqual(aba.disparos(), 0, info)
                    # Retomada apos recuperacao do banco bloqueia como ambiguidade
                    blq2 = outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave)
                    self.assertIsNotNone(blq2)
                    self.assertTrue(envio.e_incerto(blq2[1]), blq2)

    def test_erro_sqlite_em_leitura_equivalentes_e_outbox_bloqueia_sem_disparar(self):
        """I3b: erro SQLite lendo candidatos_alerta ou outbox nao libera envio."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba, _ = self.montar_aba_49h("candidato:10", "3EB0EQ000001")

        def deny_cand(action, table, *_):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == "candidatos_alerta" else sqlite3.SQLITE_OK

        con.set_authorizer(deny_cand)
        try:
            with self.canal(aba):
                blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7)
        finally:
            con.set_authorizer(None)
        self.assertIsNotNone(blq)
        self.assertFalse(blq[0])
        self.assertEqual(aba.disparos(), 0)

        def fail_read(sql, _args):
            if "FROM outbox" in sql:
                raise sqlite3.OperationalError("busy")

        proxy = _ConnProxy(con, on_execute=fail_read)
        with self.canal(aba):
            blq2 = outbox.adotar_legado(proxy, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7)
        self.assertIsNotNone(blq2)
        self.assertFalse(blq2[0])

    def test_erro_sqlite_em_descarte_de_incerto_nao_inverte_dono_da_prova(self):
        """I3c (incerto SQL1/commit1): erro SQLite nao libera origem nem inverte dono original da prova."""
        con = self.banco()
        chave = _chave_rel(self.TEXTO)
        a1 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=chave, agora_dt=AGORA)
        a2 = self.legado(con, self.TEXTO)
        a3 = self.legado(con, self.TEXTO)
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0IN000001")
        aba.chats[LID]["msgs"][-1]["t"] -= 49 * 3600
        self.incerto(f"outbox:{a2}", suf)

        def fail_update(sql, _args):
            if sql.startswith("UPDATE outbox"):
                raise sqlite3.OperationalError("database is locked")

        proxy = _ConnProxy(con, on_execute=fail_update)
        with self.canal(aba):
            blq = outbox.adotar_legado(proxy, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave)
            self.assertIsNotNone(blq)
            self.assertFalse(blq[0])
            # Mesmo que outra rota reconcilie `chave` antes da drenagem, `herdado_de` preserva a origem em `outbox:a2`
            aba.chats[LID]["msgs"][-1]["acks"] = [2]
            if envio.pendente(chave):
                rr.reconciliar_incertos()
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
            outbox.aplicar_reconciliacao(con)
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        des = self.des(con)
        self.assertEqual((self.enviados(con), des[a2], des[a1], des[a3], aba.disparos()), (1, "enviado", envio.DESFECHO_DUPLICATA, envio.DESFECHO_DUPLICATA, 0))

    def test_estado_ocupado_bloqueia_e_nao_trava_coleta(self):
        """EstadoOcupado em adotar_legado e _resolver_chave bloqueia; falha SQLite em enfileirar nao derruba coleta."""
        con = self.banco()
        a1 = self.legado(con, self.TEXTO)
        with mock.patch.object(envio, "exclusao_estado", side_effect=envio.EstadoOcupado("ocupado")):
            blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=_chave_rel(self.TEXTO))
            self.assertIsNotNone(blq)
            self.assertEqual(envio.codigo(blq[1]), envio.POSSE)
            chave_r, blq_r = outbox._resolver_chave(con, self.linhas(con)[0])
            self.assertTrue(chave_r)
            self.assertEqual(envio.codigo(blq_r[1]), envio.POSSE)

        # ciclo.executar_ciclo e prioridade.despachar nao quebram se enfileirar falhar com sqlite3.Error
        p = Path(self._tmp.name)
        with mock.patch.object(outbox, "enfileirar", side_effect=sqlite3.OperationalError("busy")):
            rc = ciclo.executar_ciclo(
                rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                montar_mensagem=lambda *a, **k: self.TEXTO, estado_path=p / "e.json", hist_path=p / "h.jsonl",
                enviar_zap=True, enviar_fn=lambda _t: (False, "[sessao_indisponivel] fora"), persistir=False, pausa_retentativa_s=-1,
            )
            self.assertEqual(rc, 1)


# ============================================================================ I4: dois enviados / descarte de dono / crash
class UmEnviadoEUnicoDonoTest(Base7):
    def test_queda_apos_passar_prova_seguida_de_fechamento_nao_gera_dois_enviados(self):
        """I4a (CLOSE_descartar_alertas / CLOSE_tentativas_esgotadas): queda antes de descartar nao produz 2 enviados."""
        for modo in ("descartar_alertas", "tentativas_esgotadas"):
            with self.subTest(modo=modo):
                self.limpar_diario()
                con = self.banco()
                con.execute("DELETE FROM outbox")
                con.execute("DELETE FROM candidatos_alerta")
                con.commit()
                self.candidato(con, 10, 7, self.TEXTO)
                a1 = self.alerta(con, "candidato:10")
                a2 = self.alerta(con, self.kv())
                aba, _ = self.montar_aba_49h(self.kv(), f"3EB0CL{modo[:4]}")
                if modo == "tentativas_esgotadas":
                    con.execute("UPDATE outbox SET tentativas=?", (outbox.MAX_TENTATIVAS,))
                    con.commit()

                class Queda(BaseException):
                    pass

                with mock.patch.object(outbox, "_descartar_copia", side_effect=Queda("queda")):
                    with self.assertRaises(Queda):
                        outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)

                if modo == "descartar_alertas":
                    outbox.descartar_alertas(con)
                else:
                    outbox.encerrar_vencidas(con, AGORA)
                des = self.des(con)
                self.assertEqual((self.enviados(con), des[a2], des[a1], aba.disparos()), (1, "enviado", envio.DESFECHO_DUPLICATA, 0))

    def test_corrida_thread_close_nao_gera_dois_enviados(self):
        """I4b (THREAD_CLOSE): descartar_alertas concorrente nao gera 2 enviados."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.alerta(con, "candidato:10")
        self.alerta(con, self.kv())
        aba, _ = self.montar_aba_49h(self.kv(), "3EB0TC000001")
        orig_desc = outbox._descartar_copia
        th_info = []
        lancou = False

        def hook_desc(c, oid, motivo, **kw):
            nonlocal lancou
            if not lancou:
                lancou = True
                th, pronto, err = _disparar_em_thread(outbox.descartar_alertas)
                th_info.append((th, err))
                pronto.wait(0.25)
            return orig_desc(c, oid, motivo, **kw)

        with mock.patch.object(outbox, "_descartar_copia", side_effect=hook_desc):
            outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
        for th, err in th_info:
            th.join(5.0)
            self.assertEqual(err, [])
        self.assertLessEqual(self.enviados(con), 1)
        self.assertEqual(aba.disparos(), 0)

    def test_corrida_opposite_owners_preserva_dono_da_prova(self):
        """I4c (OPPOSITE_OWNERS): dois adotantes concorrentes nunca descartam ambos nem o dono da prova."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, "candidato:10")
        a2 = self.alerta(con, self.kv())
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0OO000001")
        aba.chats[LID]["msgs"][-1]["t"] -= 49 * 3600
        orig_lev = outbox._levantar
        th_info = []
        lancou = False

        def late(cb):
            envio.marcar(self.kv(), "confirmado", **_ref(self.TEXTO, suf))
            return outbox.adotar_legado(cb, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7)

        def hook_lev(*args):
            nonlocal lancou
            lev = orig_lev(*args)
            if not lancou and threading.current_thread() is threading.main_thread():
                lancou = True
                th, pronto, err = _disparar_em_thread(late)
                th_info.append((th, err))
                pronto.wait(0.25)
            return lev

        with mock.patch.object(outbox, "_levantar", side_effect=hook_lev):
            outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
        for th, err in th_info:
            th.join(5.0)
            self.assertEqual(err, [])
        des = self.des(con)
        vivos = [oid for oid, d in des.items() if d != envio.DESFECHO_DUPLICATA]
        self.assertEqual(len(vivos), 1, des)
        # Quando quem detem a prova organiza em seguida (ou vence antes), o dono da prova continua vivo
        self.limpar_diario()
        con.execute("DELETE FROM outbox")
        con.commit()
        a1b = self.alerta(con, "candidato:10")
        a2b = self.alerta(con, self.kv())
        envio.marcar(self.kv(), "confirmado", **_ref(self.TEXTO, suf))
        outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
        des2 = self.des(con)
        self.assertEqual((des2[a1b], des2[a2b]), (envio.DESFECHO_DUPLICATA, None), des2)

    def test_crash_real_subprocesso_libera_trava_de_estado(self):
        """Queda dura (os._exit) segurando exclusao_estado libera a trava no kernel imediatamente."""
        self.assertTrue(hasattr(envio, "exclusao_estado"))
        sub_py = Path(self._tmp.name) / "crash_lock.py"
        sub_py.write_text(
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from radar import envio\n"
            "with envio.exclusao_estado(espera_s=2.0):\n"
            "    print('LOCKED', flush=True)\n"
            "    os._exit(1)\n",
            encoding="utf-8",
        )
        proc = subprocess.run([sys.executable, str(sub_py), os.getcwd()], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("LOCKED", proc.stdout)
        with envio.exclusao_estado(espera_s=1.0):
            pass


# ============================================================================ I5: herdar concorrente
class HerdarConcorrenteTest(Base7):
    def test_herdar_nao_sobrescreve_confirmacao_concorrente(self):
        """I5 (HERDAR_RACE): confirmacao gravada concorrentemente no destino nunca e sobrescrita nem rebaixada."""
        for st_origem in ("confirmado", "incerto"):
            with self.subTest(st_origem=st_origem):
                self.limpar_diario()
                con = self.banco()
                con.execute("DELETE FROM outbox")
                con.commit()
                a1 = self.legado(con, self.TEXTO)
                chave = _chave_rel(self.TEXTO)
                aba, _ = self.montar_aba_49h(f"outbox:{a1}", "3EB0HR000001", estado=st_origem)

                orig_marcar = envio.marcar
                th_info = []
                lancou = False

                def bwrite(_cb):
                    envio.marcar(chave, "confirmado", **_ref(self.TEXTO, "3EB0HR000002"))

                def hook_marcar(ch, estado, **kw):
                    nonlocal lancou
                    if not lancou and ch == chave and kw.get("via") == "herdado" and threading.current_thread() is threading.main_thread():
                        lancou = True
                        th, pronto, err = _disparar_em_thread(bwrite)
                        th_info.append((th, err))
                        pronto.wait(0.25)
                    return orig_marcar(ch, estado, **kw)

                with mock.patch.object(envio, "marcar", side_effect=hook_marcar):
                    outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave)
                for th, err in th_info:
                    th.join(5.0)
                    self.assertEqual(err, [])
                st = envio.situacao(chave)
                self.assertEqual((st["estado"], st["msg"]), ("confirmado", "3EB0HR000002"), st)

    def test_herdar_direto_nao_sobrescreve_confirmacao_concorrente(self):
        """Chamada direta a `envio.herdar` (fora de `_organizar`) serializa e nao sobrescreve confirmacao concorrente."""
        chave = _chave_rel(self.TEXTO)
        envio.marcar("outbox:99", "confirmado", **_ref(self.TEXTO, "3EB0HD000001"))
        orig_marcar = envio.marcar
        th_info = []
        lancou = False

        def bwrite(_cb):
            envio.marcar(chave, "confirmado", **_ref(self.TEXTO, "3EB0HD000002"))

        def hook_marcar(ch, estado, **kw):
            nonlocal lancou
            if not lancou and ch == chave and kw.get("via") == "herdado" and threading.current_thread() is threading.main_thread():
                lancou = True
                th, pronto, err = _disparar_em_thread(bwrite)
                th_info.append((th, err))
                pronto.wait(0.25)
            return orig_marcar(ch, estado, **kw)

        with mock.patch.object(envio, "marcar", side_effect=hook_marcar):
            envio.herdar(chave, "outbox:99", self.ent_h())
        for th, err in th_info:
            th.join(5.0)
            self.assertEqual(err, [])
        st = envio.situacao(chave)
        self.assertEqual((st["estado"], st["msg"]), ("confirmado", "3EB0HD000002"), st)

    def test_fila_antiga_nao_sobrescreve_disparo_existente_na_chave(self):
        """`marcar_se_sem_disparo` via `fila_antiga` nunca sobrescreve disparo ja existente na chave."""
        con = self.banco()
        chave = _chave_rel(self.TEXTO)
        a1 = self.legado(con, self.TEXTO, desfecho=envio.DESFECHO_INCERTO)
        envio.marcar(chave, "confirmado", **_ref(self.TEXTO, "3EB0FA000001"))
        # Caso direto: _passar_prova via fonte='item' nunca sobrescreve chave ja marcada por outra chamada
        lev = {"ent_h": self.ent_h(), "no_diario": {}, "itens": [{"row": self.linhas(con)[0], "prova": f"item:{a1}", "fonte": ("item", self.linhas(con)[0])}]}
        self.assertFalse(outbox._passar_prova(chave, f"item:{a1}", lev))
        st = envio.situacao(chave)
        self.assertEqual((st["estado"], st["msg"]), ("confirmado", "3EB0FA000001"), st)


# ============================================================================ Cobertura das 5 mutacoes sobreviventes e ACK/M3
class CoberturaMutacoesR6Test(Base7):
    def test_mut_counter_duplicado_devolve_vaga_critica(self):
        """Mata mutacao `counter`: duplicado em CRITICA devolve a vaga critica no mesmo ciclo."""
        p = tprio.Base()
        p.setUp()
        try:
            r = tprio.regras(real=True, max_criticos_por_ciclo=1, max_total_por_ciclo=5)
            r.setdefault("piloto", {})["ativo"] = False
            c1 = p.cand(produto="critA", classe="CRITICA", score=95, r=r)
            c2 = p.cand(produto="critB", classe="CRITICA", score=80, r=r)
            enviados = []

            def canal(txt):
                if "critA" in txt:
                    return False, "[duplicado] ja no chat"
                enviados.append(txt)
                return True, "[confirmado] ok"

            prioridade.despachar(p.con, r, canal, tprio.AGORA)
            e = p.estados()
            self.assertEqual((e[c1][0], e[c2][0], len(enviados)), ("duplicado", "enviado", 1))
        finally:
            p.doCleanups()

    def test_mut_replacement_duplicado_nao_substitui_candidato_em_espera(self):
        """Mata mutacao `replacement`: duplicado nao fica em `selecionados` para substituir candidato de nota menor."""
        p = tprio.Base()
        p.setUp()
        try:
            r = tprio.regras(real=True, max_total_por_ciclo=1)
            r.setdefault("piloto", {})["ativo"] = False
            c1 = p.cand(produto="a", score=90, r=r)
            c2 = p.cand(produto="b", score=80, r=r)
            c3 = p.cand(produto="c", score=70, r=r)
            enviados = []

            def canal(txt):
                if "score 90" in txt:
                    return False, "[duplicado] ja no chat"
                enviados.append(txt)
                return True, "[confirmado] ok"

            prioridade.despachar(p.con, r, canal, tprio.AGORA)
            e = p.estados()
            self.assertEqual((e[c1][0], e[c2][0], e[c3][0], len(enviados)), ("duplicado", "enviado", "pendente", 1))
        finally:
            p.doCleanups()

    def test_mut_chain_limit_tres_chaves_sem_msg_uma_prova(self):
        """Mata mutacao `chain_limit`: dois saltos de heranca sem msg continuam sendo 1 prova so."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.candidato(con, 11, 7, self.TEXTO)
        envio.marcar(self.kv(), "incerto", alvo_h=envio.hash_id(LID), hash_texto=self.ent_h(), ent_h=self.ent_h(), conta_h=CONTA_H)
        self.assertTrue(envio.herdar("candidato:10", self.kv(), self.ent_h()))
        self.assertTrue(envio.herdar("candidato:11", "candidato:10", self.ent_h()))
        blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:11", oferta_id=7)
        self.assertIsNone(blq)

    def test_mut_cas_impede_sobrescrita_entrega_alterada_externamente(self):
        """Mata mutacao `cas`: CAS no UPDATE entrega impede sobrescrever alteracao externa concorrente."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.legado(con, self.TEXTO, tipo="alerta", origem="radar-alerta", oferta_id=7)
        envio.marcar(f"outbox:{a1}", "confirmado", **_ref(self.TEXTO, "3EB0CAS00001"))
        v = self.kv()
        orig_pp = outbox._passar_prova

        def altera_fora(*args):
            ok = orig_pp(*args)
            con_ext = db.abrir()
            try:
                con_ext.execute("UPDATE outbox SET entrega=? WHERE id=?", (v, a1))
                con_ext.commit()
            finally:
                con_ext.close()
            return ok

        with mock.patch.object(outbox, "_passar_prova", side_effect=lambda *a: altera_fora(*a) if a[0] == "candidato:10" else orig_pp(*a)):
            blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
        self.assertEqual(self.linhas(con)[0]["entrega"], v)
        self.assertIsNotNone(blq)
        self.assertFalse(blq[0])

    def test_mut_no_read_existing_rele_prova_ja_existente_no_diario(self):
        """Mata mutacao `no_read_existing`: `_passar_prova` relê o diario mesmo quando `no_diario` ja tinha a prova."""
        con = self.banco()
        chave = _chave_rel(self.TEXTO)
        a1 = self.legado(con, self.TEXTO)
        envio.marcar(f"outbox:{a1}", "confirmado", **_ref(self.TEXTO, "3EB0EX000001"))
        envio.marcar(chave, "confirmado", **_ref(self.TEXTO, "3EB0EX000001"))
        orig_pnd = outbox._prova_no_diario
        calls = {"n": 0}

        def pnd(ch, eh):
            if ch == chave:
                calls["n"] += 1
                if calls["n"] >= 2:
                    return None
            return orig_pnd(ch, eh)

        with mock.patch.object(outbox, "_prova_no_diario", side_effect=pnd):
            blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave)
        self.assertIsNotNone(blq)
        self.assertEqual(envio.codigo(blq[1]), envio.ANTES_ENTER)

    def test_ack_transicoes_e_oferta_independente_sem_reenvio_indevido(self):
        """Transicoes ACK 0->-1 (diagnostico de erro_servico sem reenvio) e 0->2 nao duplicam nem travam nova oferta."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0ACK00001", ack=0)
        with self.canal(aba):
            self.entregar_alerta(con, self.TEXTO, cid=10)
            aba.chats[LID]["msgs"][-1]["acks"] = [-1]
            res = rr.reconciliar_incertos()
            self.assertEqual(res[0]["estado"], "incerto")
            self.assertIn("erro_servico", envio.situacao("candidato:10").get("motivo", ""))
            # Nova oferta independente com o mesmo texto segue normalmente
            self.candidato(con, 20, 8, self.TEXTO)
            self.entregar_alerta(con, self.TEXTO, oferta_id=8, cid=20)
        self.assertEqual(aba.disparos(), 1)

        # Politica M3 preservada: legado encerrado como expirado_ttl nao bloqueia entrega nova
        self.limpar_diario()
        con.execute("DELETE FROM outbox")
        con.commit()
        a_old = self.legado(con, self.TEXTO, desfecho="expirado_ttl")
        aba2, _ = self.montar_aba_49h(f"outbox:{a_old}", "3EB0M3000001")
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=_chave_rel(self.TEXTO), agora_dt=AGORA)
        with self.canal(aba2):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        self.assertEqual(aba2.disparos(), 1)


if __name__ == "__main__":
    unittest.main()
