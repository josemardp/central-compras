"""S02-R8: regressao dos cinco impedimentos da revisao independente da S02-R7, leitura simultanea no Windows, origem
da prova em copias antigas e as sete mutacoes que sobreviveram aos dez modulos.

Tudo simulado em pasta temporaria: pagina, transporte, posse, relogio e banco sintetico. Sem WhatsApp real, CDP,
auxiliar real ou base oficial. Os impedimentos entram pelos consumidores reais (prioridade, varredura, ciclo, fila).
"""

import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from radar import db, envio, maquina, outbox, prioridade
from scripts import rastrear_robos_bf as rr
from tests import test_envio_r7 as r7
from tests.test_envio_r2 import _enfileirar
from tests.test_envio_r3 import AGORA
from tests.test_envio_r5 import CONTA_H, _chave_rel, _msg_valida, _ref
from tests.test_envio_seguro import LID, aba_padrao

_espera = threading.Event().wait      # time.sleep e anulado pela base dos testes; este nao


def _em_outra_conexao(fn):
    """Roda `fn(con)` em outra thread, com conexao propria, e espera terminar."""
    th, _pronto, erro = r7._disparar_em_thread(fn)
    th.join(15.0)
    if th.is_alive() or erro:
        raise AssertionError(f"execucao concorrente falhou: {erro}")


class Base8(r7.Base7):
    def outro_ve(self):
        con = db.abrir()
        try:
            return {r["id"]: r["desfecho"] for r in con.execute("SELECT id, desfecho FROM outbox ORDER BY id")}
        finally:
            con.close()

    def provas(self, con, chave="candidato:10"):
        return outbox._levantar(con, chave, self.TEXTO, "alerta", "radar-alerta", 7)["provas"]

    def candidato_via_prioridade(self, con, cid, enviar_fn, oferta_id=7):
        c = {"id": cid, "oferta_id": oferta_id, "produto": "p", "classe": "ALTA", "score": 1.0, "preco_final": 10.0,
             "cupom": None, "status_cupom": "", "url": "u", "mensagem": self.TEXTO, "criado_em": "2026-12-13 09:00:00"}
        estados = []
        prioridade._entregar(con, c, "x", True, enviar_fn, {}, AGORA, lambda _c, e, m: estados.append((e, m)))
        return estados[-1]


# ============================================================================ 1. duas rotas, uma entrega
class DuasRotasTest(Base8):
    def _rodar(self, rota_b, ack_final):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.candidato(con, 11, 7, self.TEXTO)
        aba = aba_padrao()
        aba.acks = [0]

        def b(cb):
            if rota_b == "varredura":
                blq = outbox.adotar_legado(cb, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7)
                if not blq:
                    envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.kv())
            else:
                self.candidato_via_prioridade(cb, 11, rr.enviar_whatsapp)
            if ack_final != 0:
                aba.chats[LID]["msgs"][-1]["acks"] = [ack_final]
                rr.reconciliar_incertos()

        def pausado(texto):          # candidato 10 ja foi autorizado; a outra rota roda antes de ele entrar no canal
            _em_outra_conexao(b)
            return rr.enviar_whatsapp(texto)

        with self.canal(aba):
            estado, motivo = self.candidato_via_prioridade(con, 10, pausado)
        return con, aba, estado, motivo

    def test_ack_negativo_nao_dispara_de_novo_por_outra_chave(self):
        for rota_b in ("varredura", "candidato"):
            for rep in range(3):
                with self.subTest(rota_b=rota_b, rep=rep):
                    self.limpar_diario()
                    con = self.banco()
                    for t in ("outbox", "candidatos_alerta"):
                        con.execute(f"DELETE FROM {t}")
                    con.commit()
                    con, aba, _estado, motivo = self._rodar(rota_b, -1)
                    self.assertEqual(aba.disparos(), 1, motivo)
                    self.assertEqual(len(self.provas(con)), 1)
                    self.assertTrue(envio.pendente("candidato:10"), envio.situacao("candidato:10"))

    def test_ack_zero_e_confirmado_mantem_uma_prova_e_um_disparo(self):
        for ack in (0, 2):
            with self.subTest(ack=ack):
                self.limpar_diario()
                con = self.banco()
                for t in ("outbox", "candidatos_alerta"):
                    con.execute(f"DELETE FROM {t}")
                con.commit()
                con, aba, estado, motivo = self._rodar("varredura", ack)
                self.assertEqual((aba.disparos(), len(self.provas(con))), (1, 1), motivo)
                self.assertEqual(estado == "enviado", ack == 2, (estado, motivo))

    def test_oferta_independente_segue_com_a_outra_incerta(self):
        con, aba, _e, _m = self._rodar("varredura", -1)
        self.candidato(con, 20, 8, self.TEXTO)
        aba.acks = [1]
        with self.canal(aba):
            estado, motivo = self.candidato_via_prioridade(con, 20, rr.enviar_whatsapp, oferta_id=8)
        self.assertEqual((estado, aba.disparos()), ("enviado", 2), motivo)


# ============================================================================ 2. fila ou equivalencias nao verificaveis
class SemFilaNaoDisparaTest(Base8):
    def _ciclo_persistindo(self):
        p = Path(self._tmp.name)
        from radar import ciclo

        with mock.patch.object(maquina, "pode_rodar", return_value=(True, "")):
            return ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                        montar_mensagem=lambda *a, **k: self.TEXTO, estado_path=p / "e.json",
                                        hist_path=p / "h.jsonl", enviar_zap=True, enviar_fn=rr.enviar_whatsapp,
                                        pausa_retentativa_s=-1)

    def test_banco_ocupado_na_abertura_preserva_coleta_e_nao_dispara(self):
        con = self.banco()
        self.legado(con, self.TEXTO)
        aba, _ = self.montar_aba_49h("outbox:1", "3EB0BA000001")
        with self.canal(aba), mock.patch.object(db, "abrir", side_effect=sqlite3.OperationalError("database is locked")):
            rc = self._ciclo_persistindo()
        self.assertEqual((aba.disparos(), rc), (0, 1))
        self.assertTrue((Path(self._tmp.name) / "h.jsonl").read_text(encoding="utf-8").strip())
        with self.canal(aba):
            self.assertEqual(self._ciclo_persistindo(), 0)      # retomada: a prova antiga e adotada
        self.assertEqual(aba.disparos(), 0)

    def test_tabela_de_candidatos_ausente_bloqueia(self):
        con = self.banco()
        aba, _ = self.montar_aba_49h("candidato:10", "3EB0TB000001")
        con.execute("DROP TABLE candidatos_alerta")
        con.commit()
        with self.canal(aba):
            blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.kv(), oferta_id=7)
            ok, info = blq if blq else envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.kv())
        self.assertEqual((ok, aba.disparos()), (False, 0), info)

    def test_adocao_sem_conexao_bloqueia(self):
        blq = outbox.adotar_legado(None, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=_chave_rel(self.TEXTO))
        self.assertIsNotNone(blq)
        self.assertFalse(blq[0])


# ============================================================================ 3. descarte concluido e respeitado
class DescartadoNaoSaiTest(Base8):
    def _fila(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, "candidato:10")
        return con, a1

    def _conferir(self, con, a1, aba):
        self.assertEqual((aba.disparos(), self.des(con)[a1]), (0, "descartado_alertas_desligados"))

    def test_descarte_entre_pendentes_e_resolver_chave(self):
        con, a1 = self._fila()
        aba = aba_padrao()
        orig = outbox._resolver_chave
        feito = []

        def depois_do_descarte(c, row):
            if not feito:
                feito.append(1)
                _em_outra_conexao(outbox.descartar_alertas)
                self.assertEqual(self.outro_ve()[a1], "descartado_alertas_desligados")
            return orig(c, row)

        with self.canal(aba), mock.patch.object(outbox, "_resolver_chave", side_effect=depois_do_descarte):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        self._conferir(con, a1, aba)

    def test_descarte_depois_de_resolver_e_antes_do_canal(self):
        con, a1 = self._fila()
        aba = aba_padrao()

        def pausado(texto):
            _em_outra_conexao(outbox.descartar_alertas)
            return rr.enviar_whatsapp(texto)

        with self.canal(aba):
            outbox.drenar(con, pausado, agora_dt=AGORA)
        self._conferir(con, a1, aba)

    def test_origem_nao_dispara_se_a_fila_da_entrega_foi_descartada_no_meio(self):
        con, a1 = self._fila()
        aba = aba_padrao()

        def pausado(texto):
            _em_outra_conexao(outbox.descartar_alertas)
            return rr.enviar_whatsapp(texto)

        with self.canal(aba):
            self.candidato_via_prioridade(con, 10, pausado)
        self._conferir(con, a1, aba)


# ============================================================================ o que muda ENTRE a conferencia e o disparo
class NoPontoDoDisparoTest(Base8):
    def _com_prova_no_preparo(self, chave_nova):
        """Um registro offline (sem passar pelo canal) surge depois da 1a conferencia, ao gerar o id."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        aba.ganchos["gerar_id"] = lambda _a: self.incerto(chave_nova, "3EB0PD000001")
        with self.canal(aba):
            estado, motivo = self.candidato_via_prioridade(con, 10, rr.enviar_whatsapp)
        self.assertEqual((estado, aba.disparos()), ("falha_envio", 0), motivo)
        self.assertIn(envio.INCERTO, motivo)

    def test_prova_em_chave_equivalente_durante_o_preparo(self):
        self._com_prova_no_preparo(self.kv())

    def test_prova_na_propria_chave_durante_o_preparo(self):
        self._com_prova_no_preparo("candidato:10")

    def test_falha_ao_reconferir_a_fila_bloqueia(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        with self.canal(aba), mock.patch.object(outbox, "_retirados", side_effect=sqlite3.OperationalError("busy")):
            estado, motivo = self.candidato_via_prioridade(con, 10, rr.enviar_whatsapp)
        self.assertEqual((estado, aba.disparos()), ("falha_envio", 0), motivo)

    def test_linha_descartada_nao_chega_nem_a_um_canal_sem_conferencia(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.alerta(con, "candidato:10")
        _enfileirar(con, "relatorio seguinte", "[tempo_esgotado] x", entrega="relatorio:s", agora_dt=AGORA)
        orig = outbox._resolver_chave
        chamados = []

        def descarta_antes(c, row):
            if row["tipo"] == "alerta":
                _em_outra_conexao(outbox.descartar_alertas)
            return orig(c, row)

        def canal(texto):
            chamados.append(texto)
            return envio.resultado(envio.CONFIRMADO, "ok")

        with mock.patch.object(outbox, "_resolver_chave", side_effect=descarta_antes):
            outbox.drenar(con, canal, agora_dt=AGORA)
        self.assertEqual(len(chamados), 1, chamados)                  # so o relatorio
        self.assertIn("relatorio seguinte", chamados[0])


# ============================================================================ 4. fechamento: prova unica e bloqueio
class FechamentoTest(Base8):
    def test_bloqueio_da_organizacao_e_respeitado(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, "candidato:10")
        a2 = self.alerta(con, self.kv())
        self.montar_aba_49h(self.kv(), "3EB0FE000001")
        self.assertTrue(envio.herdar("candidato:10", self.kv(), self.ent_h()))
        con.execute("CREATE TEMP TRIGGER trava_entrega BEFORE UPDATE OF entrega ON outbox BEGIN SELECT RAISE(IGNORE); END")
        outbox.descartar_alertas(con)
        # a linha do candidato fica bloqueada (a organizacao dela falha); a dona da prova fecha, sem segundo enviado
        self.assertEqual(self.des(con), {a1: envio.DESFECHO_DUPLICATA, a2: "enviado"})
        self.assertFalse(con.in_transaction)

    def test_bloqueio_deixa_a_linha_como_esta(self):
        con = self.banco()
        a1 = self.alerta(con, "candidato:10")
        self.candidato(con, 10, 7, self.TEXTO)
        self.montar_aba_49h(self.kv(), "3EB0FE000003")
        with mock.patch.object(outbox, "_organizar", return_value=(None, envio.resultado(envio.ANTES_ENTER, "x"))):
            outbox.descartar_alertas(con)
        self.assertEqual(self.des(con), {a1: None})

    def test_uma_linha_so_com_a_prova_na_chave_equivalente(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, "candidato:10")
        self.montar_aba_49h(self.kv(), "3EB0FE000002")
        outbox.descartar_alertas(con)
        self.assertEqual(self.des(con), {a1: "enviado"})


# ============================================================================ 5. erro de commit nao deixa escrita pendente
class CommitFalhoTest(Base8):
    def _falho(self, con):
        def estoura():
            raise sqlite3.OperationalError("database is locked")

        return r7._ConnProxy(con, on_commit=estoura)

    def _nada_mudou(self, con, antes):
        self.assertFalse(con.in_transaction)
        con.commit()                                  # um commit posterior nao pode confirmar o que falhou
        self.assertEqual(self.outro_ve(), antes)

    def test_enfileirar(self):
        con = self.banco()
        self.alerta(con, "candidato:10")
        antes = self.outro_ve()
        with self.assertRaises(sqlite3.OperationalError):
            outbox.enfileirar(self._falho(con), "outro texto", "rastreador-ares", "[tempo_esgotado] x", entrega="relatorio:z")
        self._nada_mudou(con, antes)

    def test_fechamento_de_uma_e_de_varias_linhas(self):
        for n in (1, 2):
            with self.subTest(linhas=n):
                con = self.banco()
                con.execute("DELETE FROM outbox")
                con.commit()
                for i in range(n):
                    _enfileirar(con, f"{self.TEXTO} {i}", "[tempo_esgotado] x", entrega=f"candidato:{30 + i}", tipo="alerta",
                                origem="radar-alerta", oferta_id=7, agora_dt=AGORA)
                antes = self.outro_ve()
                with self.assertRaises(sqlite3.OperationalError):
                    outbox.descartar_alertas(self._falho(con))
                self._nada_mudou(con, antes)

    def test_gravar_resultado_e_promover(self):
        con = self.banco()
        a1 = self.alerta(con, "candidato:10")
        antes = self.outro_ve()
        for fn in (lambda c: outbox._gravar_resultado(c, {"id": a1}, False, "[incerto] x"),
                   lambda c: outbox._promover(c, a1, None)):
            with self.assertRaises(sqlite3.OperationalError):
                fn(self._falho(con))
            self._nada_mudou(con, antes)

    def test_oserror_em_enfileirar_nao_escapa_do_ciclo(self):
        from radar import ciclo

        self.banco()
        p = Path(self._tmp.name)
        with mock.patch.object(outbox, "enfileirar", side_effect=OSError("disco")):
            rc = ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                      montar_mensagem=lambda *a, **k: self.TEXTO, estado_path=p / "e.json",
                                      hist_path=p / "h.jsonl", enviar_zap=True, persistir=False, pausa_retentativa_s=-1,
                                      enviar_fn=lambda _t: (False, "[sessao_indisponivel] fora"))
        self.assertEqual(rc, 1)


# ============================================================================ leitura simultanea (Windows)
class LeituraSimultaneaTest(Base8):
    def _gravar_com_leitor(self, arquivo, gravar):
        """Um leitor de fora (sem trava) segura o arquivo aberto por um instante enquanto ele e substituido."""
        f = open(self.pasta() / arquivo, "rb")
        timer = threading.Timer(0.3, f.close)
        timer.start()
        try:
            gravar()
        finally:
            timer.join()
            f.close()

    def test_leitor_externo_nao_derruba_a_gravacao(self):
        envio.marcar("k:1", "incerto", **_ref(self.TEXTO, "3EB0WIN00001"))
        self._gravar_com_leitor(envio.ARQ_PENDENTES, lambda: envio.marcar("k:2", "incerto", **_ref(self.TEXTO, "3EB0WIN00002")))
        self._gravar_com_leitor(envio.ARQ_DIARIO, envio._compactar)
        self.assertTrue(envio.pendente("k:1") and envio.pendente("k:2"))

    def test_situacao_e_gravacao_nao_se_atropelam(self):
        envio.marcar("k:1", "incerto", **_ref(self.TEXTO, "3EB0WIN00003"))
        lendo = threading.Event()
        orig = envio._ler_pendentes
        lentas = []

        def ler_devagar():
            if threading.current_thread() is threading.main_thread():
                return orig()
            with open(self.pasta() / envio.ARQ_PENDENTES, "rb"):
                lendo.set()
                _espera(8.0)      # mais que a janela de retentativa do replace: so a trava segura
            lentas.append(1)
            return orig()

        with mock.patch.object(envio, "_ler_pendentes", side_effect=ler_devagar):
            th = threading.Thread(target=envio.situacao, args=("k:1",))
            th.start()
            self.assertTrue(lendo.wait(5.0))
            envio.marcar("k:2", "incerto", **_ref(self.TEXTO, "3EB0WIN00004"))
            th.join(5.0)
        self.assertTrue(envio.pendente("k:2"))


# ============================================================================ origem da prova em copias antigas
class OrigemEmCopiaAntigaTest(Base8):
    def _cru(self, chave, estado, dias, **campos):
        """Registro como a S02-R6 gravava (sem consolidar a origem)."""
        ts = (dt.datetime.now() - dt.timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")
        reg = {"ts": ts, "chave": chave, "estado": estado, "alvo_h": envio.hash_id(LID), "hash_texto": self.ent_h(),
               "ent_h": self.ent_h(), "conta_h": CONTA_H, **campos}
        self.pasta().mkdir(parents=True, exist_ok=True)
        with envio._arq().open("a", encoding="utf-8") as f:
            f.write(json.dumps(reg) + "\n")
        envio._sombra_gravar(reg)
        if estado in envio.PENDENTE:
            pend = envio._ler_pendentes()
            pend[chave] = {k: v for k, v in reg.items() if k != "chave"}
            envio._gravar_atomico(envio._arq_pendentes(), json.dumps(pend))

    def _identidade(self, chave):
        return outbox._identidade(chave, envio.situacao(chave))

    def _so(self, testemunha):
        for arq in (envio.ARQ_DIARIO, envio.ARQ_SOMBRA, envio.ARQ_PENDENTES):
            if arq != testemunha:
                (self.pasta() / arq).unlink(missing_ok=True)

    def test_compactacao_consolida_antes_de_remover_a_raiz(self):
        for testemunha in (envio.ARQ_DIARIO, envio.ARQ_SOMBRA):
            with self.subTest(testemunha=testemunha):
                self.limpar_diario()
                self._cru("old", "confirmado", 32, via="fila_antiga", item_fila=8)
                self._cru("new", "confirmado", 2, via="herdado", herdado_de="old")
                envio._compactar()
                self.assertIsNone(envio.situacao("old"))
                self._so(testemunha)
                self.assertEqual(self._identidade("new"), "item:8")

    def test_lista_sem_o_elo_recebe_a_origem_antes_da_raiz_sair(self):
        self._cru("velha", "confirmado", 32, item_fila=8)
        self._cru("copia", "incerto", 2, herdado_de="velha")
        pend = envio._ler_pendentes()
        pend["copia"].pop("herdado_de")               # como a lista da S02-R6 gravava
        envio._gravar_atomico(envio._arq_pendentes(), json.dumps(pend))
        envio._compactar()
        self._so(envio.ARQ_PENDENTES)
        self.assertEqual(self._identidade("copia"), "item:8")

    def test_regravar_a_copia_consolida_nas_tres_testemunhas(self):
        for testemunha in (envio.ARQ_PENDENTES, envio.ARQ_DIARIO, envio.ARQ_SOMBRA):
            with self.subTest(testemunha=testemunha):
                self.limpar_diario()
                self._cru("oldP", "incerto", 3, item_fila=10)
                self._cru("newP", "incerto", 2, herdado_de="oldP")
                envio.marcar("newP", "incerto", motivo="relido")
                self._so(testemunha)
                if testemunha == envio.ARQ_PENDENTES:      # a lista so guarda a copia: a raiz nao esta mais la
                    pend = envio._ler_pendentes()
                    pend.pop("oldP")
                    envio._gravar_atomico(envio._arq_pendentes(), json.dumps(pend))
                self.assertEqual(self._identidade("newP"), "item:10")

    def test_raiz_ausente_nao_vira_prova_inventada(self):
        self._cru("orfa", "confirmado", 2, herdado_de="sumiu")
        envio.marcar("orfa", "confirmado", via="relido")
        envio._compactar()
        st = envio.situacao("orfa")
        self.assertNotIn("origem_prova", st)
        self.assertNotIn("item_fila", st)


# ============================================================================ as sete mutacoes sobreviventes da S02-R7
class MutacoesR7Test(Base8):
    def test_bypass_lock_processo_filho_segura_a_trava(self):
        codigo = ("import sys\nsys.path.insert(0, sys.argv[1])\nfrom radar import envio\n"
                  "with envio.exclusao_estado(espera_s=2.0):\n    print('LOCKED', flush=True)\n    sys.stdin.readline()\n")
        p = subprocess.Popen([sys.executable, "-c", codigo, os.getcwd()], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(), "LOCKED")
            with self.assertRaises(envio.EstadoOcupado):
                with envio.exclusao_estado(espera_s=0.2):
                    pass
        finally:
            p.communicate("\n", timeout=15)
        with envio.exclusao_estado(espera_s=1.0):
            pass

    def test_no_rollback_cas(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.alerta(con, "candidato:10")
        self.alerta(con, self.kv())
        self.montar_aba_49h(self.kv(), "3EB0CAS00002")
        antes = self.outro_ve()
        con.execute("CREATE TEMP TRIGGER trava_entrega BEFORE UPDATE OF entrega ON outbox BEGIN SELECT RAISE(IGNORE); END")
        blq = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
        self.assertFalse(blq[0])
        self.assertFalse(con.in_transaction)
        con.commit()
        self.assertEqual(self.outro_ve(), antes)

    def test_sem_contestado_fila_antiga_nao_substitui_contestacao(self):
        envio.marcar("k:c", envio.CONTESTADO, **_ref(self.TEXTO, "3EB0CT000001"))
        self.assertFalse(envio.marcar_se_sem_disparo("k:c", "incerto", via="fila_antiga", item_fila=1))
        self.assertEqual(envio.situacao("k:c")["estado"], envio.CONTESTADO)

    def test_ack_minus2_e_demais_negativos_sao_erro_do_servico(self):
        msg_id = f"true_{LID}_3EB0AK000001"
        m = {"existe": True, "id": msg_id, "fromMe": True, "remote": LID, "body": self.TEXTO}
        for ack in (-1, -2, -9):
            self.assertEqual(rr._avaliar({**m, "ack": ack}, msg_id, LID, self.ent_h()), ("erro_servico", ack))

    def test_no_compact_origin(self):
        """A copia resolvida (regravada sem repetir a origem) conserva `origem_prova` na recuperacao so pelo diario."""
        envio.marcar("raiz", "incerto", via="fila_antiga", item_fila=8, origem_prova="item:8", ent_h=self.ent_h())
        self.assertTrue(envio.herdar("copia", "raiz", self.ent_h()))
        envio.marcar("copia", "confirmado", ack=2)
        envio._compactar()
        for arq in (envio.ARQ_SOMBRA, envio.ARQ_PENDENTES):
            (self.pasta() / arq).unlink(missing_ok=True)
        self.assertEqual(envio.situacao("copia").get("origem_prova"), "item:8")

    def test_no_eq_err_banco_ocupado_lendo_candidatos(self):
        con = self.banco()
        aba, _ = self.montar_aba_49h("candidato:10", "3EB0EQ000002")

        def ocupado(sql, _a):
            if "FROM candidatos_alerta" in sql:
                raise sqlite3.OperationalError("database is locked")

        with self.canal(aba):
            blq = outbox.adotar_legado(r7._ConnProxy(con, on_execute=ocupado), texto=self.TEXTO, origem="radar-alerta",
                                       tipo="alerta", entrega=self.kv(), oferta_id=7)
            ok, info = blq if blq else envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.kv())
        self.assertEqual((ok, aba.disparos()), (False, 0), info)

    def test_no_lock_fila_confirmacao_concorrente_nao_vira_incerto(self):
        orig = envio.marcar
        outros = []

        def confirma():
            orig("k:f", "confirmado", **_ref(self.TEXTO, "3EB0LF000001"))

        def marcar(ch, estado, **kw):
            if kw.get("via") == "fila_antiga" and not outros:
                th = threading.Thread(target=confirma)
                outros.append(th)
                th.start()
                th.join(0.3)
            return orig(ch, estado, **kw)

        with mock.patch.object(envio, "marcar", side_effect=marcar):
            envio.marcar_se_sem_disparo("k:f", "incerto", via="fila_antiga", item_fila=1)
        outros[0].join(5.0)
        self.assertEqual(envio.situacao("k:f")["estado"], "confirmado")


if __name__ == "__main__":
    unittest.main()
