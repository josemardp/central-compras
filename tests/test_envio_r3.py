"""S02-R3: reproducao do parecer do Codex sobre a S02-R2 (7c67d83) e dos casos achados na releitura, antes e depois.

Tudo simulado: pagina, transporte, posse, relogio e banco em pasta temporaria. Telefone, ids e textos sao ficticios. Sem
WhatsApp, CDP ou auxiliar real. Os testes usam as rotas que ja existiam na S02-R2 (ciclo, fila, reconciliacao, canal, ponte
JS e banco), para falharem la por comportamento. As falhas sao INJETADAS; nenhuma foi vista na operacao.
"""

import contextlib
import datetime as dt
import gc
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radar import caminhos, ciclo, db, envio, outbox, prioridade
from scripts import rastrear_robos_bf as rr
from tests.test_envio_r2 import R2, Morte, _enfileirar, _marcar_incerto
from tests.test_envio_seguro import CONTA, LID, AbaFalsa, PaginaFalsa, aba_padrao, playwright_falso

AGORA = dt.datetime(2026, 12, 13, 10, 0)
OUTRA_CONTA = "551193333444@c.us"
LID_NOVO = "90009@lid"
RAIZ = Path(__file__).resolve().parents[1]


class R3(R2):
    def setUp(self):
        super().setUp()
        self.addCleanup(gc.collect)

    def pasta(self) -> Path:
        return Path(self._tmp.name) / "radar"

    def configurar_conta(self, wid):
        (Path(self._tmp.name) / "config.json").write_text(json.dumps({"conta_esperada": wid}), encoding="utf-8")

    def ciclo(self, texto, origem="rastreador-ares"):
        p = Path(self._tmp.name)
        return ciclo.executar_ciclo(rotulo="ares", origem=origem, coletar=lambda: {"modelos": {}},
                                    montar_mensagem=lambda *a, **k: texto, estado_path=p / "e.json", hist_path=p / "h.jsonl",
                                    enviar_zap=True, enviar_fn=rr.enviar_whatsapp, persistir=False, pausa_retentativa_s=-1)

    def legado(self, con, texto, *, tipo="relatorio", origem="rastreador-ares", desfecho=None, oferta_id=None, tentativas=1,
               expira="2099-01-01 00:00:00", criado="2026-12-13 09:00:00", enviado=None) -> int:
        """Linha como o codigo do esquema 4 gravava: sem a coluna `entrega`."""
        cur = con.execute("INSERT INTO outbox (criado_em, origem, texto, tentativas, ultimo_erro, tipo, expira_em, oferta_id, desfecho, enviado_em) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?)", (criado, origem, texto, tentativas, "[posse_ocupada] x", tipo, expira, oferta_id, desfecho, enviado))
        con.commit()
        return int(cur.lastrowid)

    def na_aba(self, aba, texto, ack=2, cid=LID) -> str:
        """Poe uma mensagem na conversa e devolve o sufixo do id (o que o diario guarda)."""
        aba.mensagem(cid, texto, ack=ack)
        return aba.chats[cid]["msgs"][-1]["id"].rsplit("_", 1)[1]

    def registro_r1(self, chave, suf, texto, estado="confirmado", alvo=LID):
        """Registro no formato da S02-R1: sem `ent_h`, sem `conta_h`."""
        envio.marcar(chave, estado, msg=suf, alvo_h=envio.hash_id(alvo), hash_texto=envio.hash_texto(texto))

    def entregar_alerta(self, con, mensagem, oferta_id=7, cid=1):
        c = {"id": cid, "oferta_id": oferta_id, "produto": "p", "classe": "ALTA", "score": 1.0, "preco_final": 10.0, "cupom": None,
             "status_cupom": "", "url": "u", "mensagem": mensagem, "criado_em": "2026-12-13 09:00:00"}
        prioridade._entregar(con, c, "x", True, rr.enviar_whatsapp, {}, AGORA, lambda *_a: None)

    def desfechos(self, con):
        return [r["desfecho"] for r in self.linhas(con)]


# ============================================================================ 1. identidade da entrega e legado
class IdentidadeLegadaTest(R3):
    MSG = "CORPO_SINTETICO relatorio do esquema antigo"

    def test_fila_antiga_sem_registro_incerta_e_o_ciclo_repetido_nao_dispara_de_novo(self):
        for nome, ack in (("aceite_pendente", 0), ("confirmada", 1)):
            with self.subTest(nome):
                con = self.banco()
                con.execute("DELETE FROM outbox")
                texto = f"{self.MSG} {nome}"
                self.legado(con, texto)
                aba = aba_padrao()
                aba.acks = [ack]
                with self.canal(aba):
                    outbox.drenar(con, rr.enviar_whatsapp)
                    for m in aba.chats[LID]["msgs"]:
                        m["acks"] = [2]
                    self.ciclo(texto)
                self.assertEqual(aba.disparos(), 1, "o mesmo relatorio nao sai duas vezes")
                self.assertEqual(self.desfechos(con), ["enviado"])

    def test_registro_antigo_da_fila_e_visto_pela_origem(self):
        casos = (("incerta", "incerto", envio.DESFECHO_INCERTO, 0), ("confirmada", "confirmado", "enviado", 2),
                 ("confirmada_com_prefixo", "confirmado", "enviado", 2))
        for nome, estado, desfecho, ack in casos:
            with self.subTest(nome):
                con = self.banco()
                con.execute("DELETE FROM outbox")
                texto = f"{self.MSG} {nome}"
                enviado_como = f"📬 *Reenvio* (a mensagem das 09:00 nao tinha saido na hora)\n\n{texto}" if "prefixo" in nome else texto
                oid = self.legado(con, texto, desfecho=desfecho, enviado="2026-12-13 09:10:00" if desfecho == "enviado" else None)
                aba = aba_padrao()
                self.registro_r1(f"outbox:{oid}", self.na_aba(aba, enviado_como, ack=ack), enviado_como, estado)
                with self.canal(aba):
                    self.ciclo(texto)
                self.assertEqual(aba.disparos(), 0)
                self.assertEqual(len(self.linhas(con)), 1, "nenhum item novo para a mesma entrega")

    def test_linha_antiga_enviada_ou_incerta_bloqueia_a_origem_mesmo_sem_diario(self):
        for nome, desfecho, enviado in (("enviada", "enviado", "2026-12-13 09:10:00"), ("incerta", envio.DESFECHO_INCERTO, None)):
            with self.subTest(nome):
                con = self.banco()
                con.execute("DELETE FROM outbox")
                texto = f"{self.MSG} {nome}"
                self.legado(con, texto, desfecho=desfecho, enviado=enviado)
                aba = aba_padrao()
                with self.canal(aba):
                    self.ciclo(texto)
                self.assertEqual(aba.disparos(), 0)

    def test_alerta_antigo_confirmado_nao_repete_pela_rota_do_candidato(self):
        con = self.banco()
        texto = "CORPO_SINTETICO alerta antigo"
        oid = self.legado(con, texto, tipo="alerta", origem="radar-alerta", oferta_id=7, desfecho="enviado", enviado="2026-12-13 09:10:00")
        aba = aba_padrao()
        prefixado = f"🔄 *Alerta atrasado, revalidado na fonte as 09:10* (detectado as 09:00). Confira antes de pagar.\n\n{texto}"
        self.registro_r1(f"outbox:{oid}", self.na_aba(aba, prefixado), prefixado)
        with self.canal(aba):
            self.entregar_alerta(con, texto)
        self.assertEqual(aba.disparos(), 0)

    def test_dois_antigos_iguais_nao_dividem_a_prova_da_origem(self):
        for rota in ("drenagem", "reconciliacao"):
            with self.subTest(rota):
                con = self.banco()
                con.execute("DELETE FROM outbox")
                texto = f"{self.MSG} {rota}"
                chave = f"relatorio:rastreador-ares:{envio.hash_texto(texto)}"
                marca = None if rota == "drenagem" else envio.DESFECHO_INCERTO
                self.legado(con, texto, desfecho=marca)
                self.legado(con, texto, desfecho=marca)
                aba = aba_padrao()
                self.registro_r1(chave, self.na_aba(aba, texto), texto)
                with self.canal(aba):
                    if rota == "drenagem":
                        outbox.drenar(con, rr.enviar_whatsapp)
                    else:
                        outbox.aplicar_reconciliacao(con, [])
                self.assertEqual(aba.disparos(), 0)
                # S02-R4, decisao do Josemar: a copia e descartada. Continua valendo que uma prova nao confirma duas entregas.
                d = self.desfechos(con)
                self.assertLessEqual(d.count("enviado"), 1, "uma prova nao confirma duas entregas")
                if rota == "drenagem":
                    self.assertEqual(sorted(d), ["descartado_duplicata", "enviado"])

    def test_dois_antigos_iguais_sem_registro_disparam_uma_vez_so(self):
        con = self.banco()
        self.legado(con, self.MSG)
        self.legado(con, self.MSG)
        aba = aba_padrao()
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp)
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual(aba.disparos(), 1)
        # S02-R4, decisao do Josemar: a copia sai como descartada (antes ficava incerta para sempre)
        self.assertEqual(sorted(self.desfechos(con)), sorted(["enviado", envio.DESFECHO_DUPLICATA]))

    def test_a_mesma_mensagem_registrada_em_duas_chaves_nao_confirma_duas_entregas(self):
        con = self.banco()
        a = _enfileirar(con, "CORPO_SINTETICO dobra", "[incerto] x", entrega="candidato:1")
        b = _enfileirar(con, "CORPO_SINTETICO dobra", "[incerto] y", entrega="candidato:2")
        aba = aba_padrao()
        suf = self.na_aba(aba, "CORPO_SINTETICO dobra")
        _marcar_incerto("candidato:1", suf, "CORPO_SINTETICO dobra")
        _marcar_incerto("candidato:2", suf, "CORPO_SINTETICO dobra")
        with self.canal(aba):
            rr.reconciliar_incertos()
        outbox.aplicar_reconciliacao(con, [])
        self.assertLessEqual(self.desfechos(con).count("enviado"), 1, (a, b, self.desfechos(con)))


# ============================================================================ 2. conta e destino
class ContaEDestinoTest(R3):
    TEXTO = "CORPO_SINTETICO prova de destino"

    def _confirmar(self, chave="relatorio:destino:1"):
        aba = aba_padrao()
        with envio.chave(chave):
            self.assertTrue(self.enviar(aba, self.TEXTO)[0])
        return aba

    def _outra_conta(self):
        self.configurar_conta(OUTRA_CONTA)
        aba = AbaFalsa().chat("90002@lid", "Voce", t=1)
        aba.conta, aba.lid = OUTRA_CONTA, "90002@lid"
        return aba

    def _fila(self, con, desfecho=None):
        oid = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:destino:1")
        if desfecho:
            con.execute("UPDATE outbox SET desfecho=? WHERE id=?", (desfecho, oid))
            con.commit()

    def test_conta_e_configuracao_trocadas_nao_promovem_em_nenhuma_rota(self):
        for rota in ("drenagem", "reconciliacao", "posse_ocupada"):
            with self.subTest(rota):
                con = self.banco()
                con.execute("DELETE FROM outbox")
                for arq in self.pasta().glob("envios*"):
                    shutil.rmtree(arq) if arq.is_dir() else arq.unlink()
                self.configurar_conta(CONTA)
                self.posse_pegar.return_value = (True, "ok")
                self._confirmar()
                self._fila(con, envio.DESFECHO_INCERTO if rota == "reconciliacao" else None)
                nova = self._outra_conta()
                with self.canal(nova):
                    if rota == "posse_ocupada":
                        self.posse_pegar.return_value = (False, "ocupada")
                    if rota == "reconciliacao":
                        outbox.aplicar_reconciliacao(con, rr.reconciliar_incertos())
                    else:
                        outbox.drenar(con, rr.enviar_whatsapp)
                self.assertEqual(nova.disparos(), 0)
                self.assertNotIn("enviado", self.desfechos(con))

    def test_so_o_lid_muda(self):
        con = self.banco()
        aba = self._confirmar()
        self._fila(con)
        nova = AbaFalsa().chat(LID_NOVO, "Voce", t=1)
        nova.lid = LID_NOVO
        with self.canal(nova):
            with envio.chave("relatorio:destino:1"):
                ok, info = self.enviar(nova, self.TEXTO)
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertFalse(ok, info)
        self.assertEqual((nova.disparos(), aba.disparos()), (0, 1))
        self.assertNotIn("enviado", self.desfechos(con))

    def test_confirmacao_antiga_sem_destino_nao_vale_como_prova(self):
        con = self.banco()
        self._fila(con)
        envio.marcar("relatorio:destino:1", "confirmado", msg="G0000001", hash_texto=envio.hash_texto(self.TEXTO))
        aba = aba_padrao()
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual(aba.disparos(), 0, "historico preservado, sem reenvio")
        self.assertEqual(self.desfechos(con), [envio.DESFECHO_INCERTO])

    def test_volta_para_a_conta_certa_recupera_o_bloqueado(self):
        con = self.banco()
        aba = self._confirmar()
        self._fila(con)
        nova = self._outra_conta()
        with self.canal(nova):
            outbox.drenar(con, rr.enviar_whatsapp)
        self.configurar_conta(CONTA)
        outbox.aplicar_reconciliacao(con, [])
        self.assertEqual((self.desfechos(con), aba.disparos() + nova.disparos()), (["enviado"], 1))


# ============================================================================ 4. diario e reconciliacao
class DiarioTest(R3):
    TEXTO = "CORPO_SINTETICO referencia completa"

    def test_tentativa_trocada_com_o_mesmo_sufixo_nao_e_resolvida_pela_leitura_antiga(self):
        for campo, novo in (("alvo_h", envio.hash_id("551191111222@c.us")), ("conta_h", envio.hash_id("551193333444")),
                            ("hash_texto", envio.hash_texto("CORPO_SINTETICO outro"))):
            with self.subTest(campo):
                for arq in self.pasta().glob("envios*"):
                    shutil.rmtree(arq) if arq.is_dir() else arq.unlink()
                aba = aba_padrao()
                suf = self.na_aba(aba, self.TEXTO)
                ref = {"msg": suf, "alvo_h": envio.hash_id(LID), "hash_texto": envio.hash_texto(self.TEXTO),
                       "conta_h": envio.hash_id("550090000000")}
                envio.marcar("candidato:9", "tentativa", **ref)

                def troca(a, _campo=campo, _novo=novo, _ref=ref):
                    del a.ganchos["msg"]
                    envio.marcar("candidato:9", "abortado")
                    envio.marcar("candidato:9", "tentativa", **{**_ref, _campo: _novo})

                aba.ganchos["msg"] = troca
                with self.canal(aba):
                    rr.reconciliar_incertos()
                atual = envio.situacao("candidato:9")
                self.assertIn(atual["estado"], envio.PENDENTE, "a tentativa nova continua sem desfecho")
                self.assertEqual(atual[campo], novo)

    def test_lista_divergente_do_diario_nao_e_apagada_pela_leitura(self):
        aba = aba_padrao()
        suf = self.na_aba(aba, self.TEXTO)
        _marcar_incerto("candidato:9", suf, self.TEXTO)
        arq = self.pasta() / envio.ARQ_PENDENTES
        dados = json.loads(arq.read_text(encoding="utf-8"))
        dados["candidato:9"]["msg"] = "GOUTRAREF01"
        arq.write_text(json.dumps(dados), encoding="utf-8")
        with self.canal(aba):
            rr.reconciliar_incertos()
        self.assertTrue(envio.pendente("candidato:9"), "divergencia fica para revisao")
        self.assertEqual(json.loads(arq.read_text(encoding="utf-8"))["candidato:9"]["msg"], "GOUTRAREF01")
        self.assertEqual(aba.disparos(), 0)

    def test_diario_perdido_entre_a_confirmacao_e_o_banco_nao_repete(self):
        for perda in ((envio.ARQ_DIARIO, envio.ARQ_PENDENTES), (envio.ARQ_DIARIO,)):
            with self.subTest(perda):
                for arq in self.pasta().glob("envios*"):
                    shutil.rmtree(arq) if arq.is_dir() else arq.unlink()
                con = self.banco()
                con.execute("DELETE FROM outbox")
                _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:perdido:1")
                aba = aba_padrao()

                def canal_que_morre(t):
                    rr.enviar_whatsapp(t)
                    raise Morte()

                with self.canal(aba):
                    with self.assertRaises(Morte):
                        outbox.drenar(con, canal_que_morre)
                    for nome in perda:
                        (self.pasta() / nome).unlink(missing_ok=True)
                    outbox.drenar(con, rr.enviar_whatsapp)
                self.assertEqual(aba.disparos(), 1)
                self.assertEqual(self.desfechos(con), ["enviado"], "a leitura do canal recupera a prova")

    def test_diario_perdido_depois_de_envio_direto_nao_repete(self):
        aba = aba_padrao()
        with envio.chave("relatorio:direto:1"):
            self.assertTrue(self.enviar(aba, self.TEXTO)[0])
            (self.pasta() / envio.ARQ_DIARIO).unlink()
            (self.pasta() / envio.ARQ_PENDENTES).unlink(missing_ok=True)
            self.enviar(aba, self.TEXTO)
        self.assertEqual(aba.disparos(), 1)

    def test_linha_interrompida_no_fim_nao_engole_o_proximo_registro(self):
        envio.marcar("k:antes", "confirmado")
        with (self.pasta() / envio.ARQ_DIARIO).open("a", encoding="utf-8") as f:
            f.write('{"ts": "2026-12-13 10:00:00", "chave": "k:meio", "est')      # processo morreu gravando
        envio.marcar("k:depois", "tentativa", msg="G1234567", alvo_h=envio.hash_id(LID), hash_texto="0" * 24)
        envio.marcar("k:mais", "confirmado")
        self.assertEqual({r["chave"] for r in envio._ler_registros()}, {"k:antes", "k:depois", "k:mais"})


# ============================================================================ 5. consistencia e concorrencia da fila
class ConcorrenciaDaFilaTest(R3):
    TEXTO = "CORPO_SINTETICO intercalado"

    def test_retorno_atrasado_nao_substitui_confirmacao_mais_recente(self):
        con1 = self.banco()
        con2 = self.banco()
        _enfileirar(con1, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:duas:1")
        aba = aba_padrao()
        aba.acks = [0]

        def lento(t):
            ret = rr.enviar_whatsapp(t)                        # primeira conexao recebe incerto
            aba.chats[LID]["msgs"][-1]["acks"] = [2]
            outbox.drenar(con2, rr.enviar_whatsapp)            # a segunda le o aceite e grava
            return ret

        with self.canal(aba):
            outbox.drenar(con1, lento)
        linha = self.linhas(con1)[0]
        self.assertEqual((linha["desfecho"], linha["enviado_em"] is not None, aba.disparos()), ("enviado", True, 1))

    def test_sucesso_tardio_nao_reescreve_a_confirmacao_anterior(self):
        con1 = self.banco()
        con2 = self.banco()
        oid = _enfileirar(con1, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:duas:2")
        aba = aba_padrao()
        relogio = iter(f"2026-12-13 10:00:{s:02d}" for s in range(1, 59))

        primeira = []

        def lento(t):
            ret = rr.enviar_whatsapp(t)
            outbox.drenar(con2, rr.enviar_whatsapp)            # a segunda conexao confirma antes de a primeira voltar
            primeira.append(con2.execute("SELECT enviado_em FROM outbox WHERE id=?", (oid,)).fetchone()[0])
            return ret

        with self.canal(aba), mock.patch.object(outbox, "agora", lambda: next(relogio)):
            outbox.drenar(con1, lento)
        linha = self.linhas(con1)[0]
        self.assertEqual((linha["desfecho"], aba.disparos()), ("enviado", 1))
        self.assertEqual(linha["enviado_em"], primeira[0], "o sucesso tardio nao reescreve a hora da confirmacao anterior")

    def test_estado_contraditorio_ja_gravado_e_reparado(self):
        con = self.banco()
        oid = _enfileirar(con, self.TEXTO, "[incerto] x", entrega="relatorio:contra:1")
        con.execute("UPDATE outbox SET enviado_em='2026-12-13 10:00:00' WHERE id=?", (oid,))
        con.commit()
        outbox.pendentes(con)
        self.assertEqual(self.desfechos(con), ["enviado"])

    def _confirmar_e_morrer(self, con, aba, agora):
        def canal_que_morre(t):
            rr.enviar_whatsapp(t)
            raise Morte()

        with self.assertRaises(Morte):
            outbox.drenar(con, canal_que_morre, agora_dt=agora)

    def test_confirmacao_e_recuperada_antes_de_vencer_ou_esgotar(self):
        for nome, tentativas, depois in (("validade", 1, AGORA + dt.timedelta(days=3)), ("tentativas", 5, AGORA)):
            with self.subTest(nome):
                con = self.banco()
                con.execute("DELETE FROM outbox")
                oid = _enfileirar(con, f"{self.TEXTO} {nome}", "[tempo_esgotado] x", entrega=f"relatorio:rec:{nome}", agora_dt=AGORA)
                con.execute("UPDATE outbox SET tentativas=? WHERE id=?", (tentativas, oid))
                con.commit()
                aba = aba_padrao()
                with self.canal(aba):
                    self._confirmar_e_morrer(con, aba, AGORA)
                    if nome == "tentativas":
                        con.execute("UPDATE outbox SET tentativas=6 WHERE id=?", (oid,))
                        con.commit()
                    outbox.drenar(con, rr.enviar_whatsapp, agora_dt=depois)
                self.assertEqual((self.desfechos(con), aba.disparos()), (["enviado"], 1))

    def test_item_vencido_com_disparo_sem_desfecho_fica_incerto_e_nao_expirado(self):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:venc:1", agora_dt=AGORA)
        aba = aba_padrao()
        aba.acks = [0]
        with self.canal(aba):
            self._confirmar_e_morrer(con, aba, AGORA)
            outbox.pendentes(con, agora_dt=AGORA + dt.timedelta(days=3))
        self.assertEqual(self.desfechos(con), [envio.DESFECHO_INCERTO])

    def test_alertas_desligados_nao_descartam_o_que_ja_foi_entregue(self):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="candidato:3", tipo="alerta", oferta_id=3)
        aba = aba_padrao()
        with self.canal(aba):
            self._confirmar_e_morrer(con, aba, None)
        outbox.descartar_alertas(con, "kill switch")
        self.assertEqual(self.desfechos(con), ["enviado"])

    def test_leitura_nao_vira_disparo_de_alerta_vencido_quando_a_tentativa_e_abortada_no_meio(self):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="candidato:4", tipo="alerta", oferta_id=4, ttl_min=1,
                    agora_dt=AGORA - dt.timedelta(hours=1))
        aba = aba_padrao()
        envio.marcar("candidato:4", "tentativa", msg="G7777777", alvo_h=envio.hash_id(LID), hash_texto=envio.hash_texto(self.TEXTO))

        def outra_execucao_aborta(*_a, **_k):
            envio.marcar("candidato:4", "abortado")
            return True, "ok"

        self.posse_pegar.side_effect = outra_execucao_aborta
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=lambda _o: (False, "encerrada"), agora_dt=AGORA)
        self.assertEqual(aba.disparos(), 0, "vencido so sai depois de revalidar")

    def test_interrupcao_antes_e_depois_de_cada_gravacao(self):
        """Morre antes ou depois de cada gravacao do diario e do banco; na retomada, nunca ha segundo disparo."""
        marcar_real = envio.marcar
        for estado in ("tentativa", "confirmado"):
            for momento in ("antes", "depois"):
                with self.subTest(estado=estado, momento=momento):
                    for arq in self.pasta().glob("envios*"):
                        shutil.rmtree(arq) if arq.is_dir() else arq.unlink()
                    con = self.banco()
                    con.execute("DELETE FROM outbox")
                    _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=f"relatorio:int:{estado}:{momento}")
                    aba = aba_padrao()

                    def morre(ch, est, _e=estado, _m=momento, **c):
                        if est == _e and _m == "antes":
                            raise Morte()
                        marcar_real(ch, est, **c)
                        if est == _e:
                            raise Morte()

                    with self.canal(aba):
                        with mock.patch.object(envio, "marcar", side_effect=morre), self.assertRaises(Morte):
                            outbox.drenar(con, rr.enviar_whatsapp)
                        outbox.drenar(con, rr.enviar_whatsapp)
                    if estado == "tentativa" and momento == "depois":
                        # tentativa registrada, sem desfecho e sem mensagem no chat: pode ter passado do Enter; nunca repete
                        self.assertEqual((aba.disparos(), self.desfechos(con)), (0, [envio.DESFECHO_INCERTO]))
                    else:
                        self.assertEqual((aba.disparos(), self.desfechos(con)), (1, ["enviado"]))


# ============================================================================ 6. prazo e contador
class PrazoEContadorTest(R3):
    def setUp(self):
        super().setUp()
        self.t = 1000.0
        for p in (mock.patch("time.monotonic", lambda: self.t),
                  mock.patch("time.sleep", lambda s: setattr(self, "t", self.t + max(0.0, float(s))))):
            p.start()
            self.addCleanup(p.stop)

    def test_cinco_rodadas_sem_saldo_dentro_do_canal_nao_gastam_tentativa(self):
        con = self.banco()
        _enfileirar(con, "CORPO_SINTETICO prazo", "[tempo_esgotado] x", entrega="relatorio:prazo:1")
        aba = aba_padrao()

        def lento(_a):
            self.t += 50

        aba.ganchos["gerar_id"] = lento
        historico = []
        with self.canal(aba):
            for _ in range(5):
                with envio.prazo(30):
                    outbox.drenar(con, rr.enviar_whatsapp)
                linha = self.linhas(con)[0]
                historico.append((aba.disparos(), linha["tentativas"], linha["desfecho"]))
            self.assertEqual(historico, [(0, 1, None)] * 5)
            self.assertEqual(len(outbox.pendentes(con)), 1, "continua elegivel")
            del aba.ganchos["gerar_id"]
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual((aba.disparos(), self.desfechos(con)), (1, ["enviado"]))

    def test_envio_direto_sem_saldo_entra_na_fila_sem_tentativa_gasta(self):
        aba = aba_padrao()
        aba.ganchos["gerar_id"] = lambda _a: setattr(self, "t", self.t + 50)
        with self.canal(aba), envio.prazo(30):
            self.ciclo("CORPO_SINTETICO direto sem saldo")
        con = self.banco()
        self.assertEqual([(r["tentativas"], r["desfecho"]) for r in self.linhas(con)], [(0, None)])
        self.assertEqual(aba.disparos(), 0)


# ============================================================================ 3. ponte: lado Python
class OrigemEPosseTest(R3):
    def test_origem_muda_depois_da_selecao_da_aba(self):
        aba = aba_padrao()
        pg = PaginaFalsa(aba)
        conteudos = []
        original = aba.js

        def espia(a):
            if "texto" in a and pg.url != PaginaFalsa.url:
                conteudos.append(a["op"])
            if a["op"] == "gerar_id":
                pg.url = "https://exemplo.invalid/"
            return original(a)

        aba.js = espia
        with mock.patch.object(rr, "sync_playwright", playwright_falso(pg)):
            ok, info = rr.enviar_whatsapp("CORPO_SINTETICO origem", tentativas=1)
        self.assertFalse(ok, info)
        self.assertEqual((aba.disparos(), conteudos), (0, []), "o texto nem chega a outra origem")

    def test_identidade_de_conta_malformada_nao_dispara(self):
        for conta in ("55009000000a0@c.us", "550090000000x@c.us", "+550090000000@c.us", "550090000000@c.us.invalid@c.us"):
            with self.subTest(conta):
                aba = aba_padrao()
                aba.conta = conta
                ok, info = self.enviar(aba, f"CORPO_SINTETICO {conta}", tentativas=1)
                self.assertFalse(ok, info)
                self.assertEqual(aba.disparos(), 0)


class PosseSemanticaTest(R3):
    def setUp(self):
        super().setUp()
        self._p_pegar.stop()
        self._p_soltar.stop()

    def _tentar(self, saida):
        def run(cmd, **_k):
            return subprocess.CompletedProcess(cmd, 0, stdout=saida.format(quem=cmd[cmd.index("--quem") + 1]), stderr="")

        with mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)), mock.patch.object(rr.subprocess, "run", side_effect=run):
            return rr._adquirir_posse_zap("central-compras: envio whatsapp [1-abcd]", espera_max_s=0)[0]

    def test_conector_data_e_horario_impossiveis(self):
        base = "ok: posse do zap josemardp com '{quem}' "
        for fim in ("atxx 13/12 21:00:00", "at 13/12 21:00:00", "até 99/99 21:00:00", "até 31/02 21:00:00", "até 00/12 21:00:00",
                    "até 13/00 21:00:00", "até 13/12 24:00:00", "até 13/12 25:99:99", "até 13/12 21:60:00", "até 13/12 21:00:61"):
            with self.subTest(fim):
                self.assertFalse(self._tentar(base + fim + " (renove antes)"))
        self.assertTrue(self._tentar(base + "até 31/12 23:59:59 (renove antes)"))


# ============================================================================ 3. ponte: JS real com WPP falso
@unittest.skipUnless(shutil.which("node"), "node nao instalado: a ponte JS nao pode ser exercitada")
class PonteJsR3Test(unittest.TestCase):
    HARNESS = r"""
const porta = %s;
const LID = '90001@lid', CONTA = '550090000000@c.us';
const ID = 'true_' + LID + '_3EB0ABCDEF12';
const dorme = ms => new Promise(r => setTimeout(r, ms));
function wpp(o) {
  o = Object.assign({conta: CONTA, lid: LID, msgs: {}, remotas: {}}, o || {});
  const estado = {auth: true};
  const W = {
    isReady: true, enviados: [], tardias: [],
    conn: {isMainReady: () => true, isAuthenticated: () => estado.auth,
           getMyUserId: () => ({_serialized: o.conta}), getMyUserLid: () => ({_serialized: o.lid})},
    whatsapp: {ChatStore: {get: id => o.semChat ? undefined : {id: {_serialized: o.chatOutro || id}}, getModelsArray: () => []},
               MsgStore: {get: id => o.msgs[id]},
               MsgKey: o.semChave ? undefined : (o.semFromString ? {} : {fromString: s => ({
                   toString: () => o.reserializa ? s + '_x' : s, fromMe: o.chaveFromMe === undefined ? true : o.chaveFromMe,
                   remote: {toString: () => o.chaveRemote || s.split('_')[1]}})})},
    chat: {generateMessageID: async id => { await dorme(5); if (o.cai === 'gerar') estado.auth = false;
                                            return {toString: () => 'true_' + id + '_3EB0ABCDEF12'}; },
           getMessageById: async id => { await dorme(5); if (o.cai === 'ler') estado.auth = false;
                                         if (o.muda === 'ler') global.window.location = {origin: 'https://exemplo.invalid'};
                                         if (o.remotas[id]) return o.remotas[id]; throw Object.assign(new Error('nao achou'), {code: 'msg_not_found'}); /* como a wa-js 4.8.5: WPPError msg_not_found */ },
           sendTextMessage: async (id, texto, opt) => { W.enviados.push({id, texto, opt});
              if (o.atraso) { await dorme(o.atraso); W.tardias.push(opt.messageId); }
              if (o.cai === 'enviar') { await dorme(5); estado.auth = false; }
              return {id: opt.messageId}; }},
  };
  return W;
}
const msg = (extra) => Object.assign({id: {toString: () => ID, fromMe: true, remote: {_serialized: LID}}, ack: 1, type: 'chat', body: 'CORPO'}, extra || {});
(async () => {
  const out = {};
  const BOA = 'https://web.whatsapp.com';
  const run = async (nome, o, a, origem) => {
    const W = wpp(o);
    global.window = {WPP: W, location: {origin: origem === undefined ? BOA : origem}};
    try { out[nome] = await porta(a); } catch (e) { out[nome] = {excecao: true}; }
    out[nome + '_n'] = W.enviados.length; out[nome + '_opt'] = W.enviados.length ? W.enviados[0].opt : null;
    return W;
  };
  const env = {op: 'enviar', id: LID, texto: 'CORPO', msg_id: ID, conta: '550090000000', limite_ms: 200};
  const ler = {op: 'msg', id: ID, conta: '550090000000', limite_ms: 200};
  const ger = {op: 'gerar_id', id: LID, conta: '550090000000', limite_ms: 200};
  await run('ok', {}, env);
  for (const [nome, url] of [['outra', 'https://exemplo.invalid'], ['http', 'http://web.whatsapp.com'], ['sem', null],
                             ['parecida', 'https://web.whatsapp.com.exemplo.invalid']]) {
    await run('env_origem_' + nome, {}, env, url);
    await run('ler_origem_' + nome, {msgs: {[ID]: msg()}}, ler, url);
    await run('ger_origem_' + nome, {}, ger, url);
    await run('est_origem_' + nome, {}, {op: 'estado'}, url);
  }
  await run('letra', {conta: '55009000000a0@c.us'}, env);
  for (const [nome, c] of [['sufixo', '550090000000@c.us.invalid@c.us'], ['espaco', '550090000000@c.us '], ['mais', '+550090000000@c.us']])
    await run('conta_suja_' + nome, {conta: c}, env);
  await run('letra_ler', {conta: '55009000000a0@c.us', msgs: {[ID]: msg()}}, ler);
  await run('chat_outro', {chatOutro: '551191111222@c.us'}, env);
  await run('sem_chave', {semChave: true}, env);
  await run('sem_fromstring', {semFromString: true}, env);
  await run('reserializa', {reserializa: true}, env);
  await run('chave_remetente_texto', {chaveFromMe: 'true'}, env);
  await run('chave_outro_chat', {chaveRemote: '551191111222@c.us'}, env);
  for (const [nome, valor] of [['texto_false', 'false'], ['texto_true', 'true'], ['um', 1], ['ausente', undefined]]) {
    const m = msg({id: {toString: () => ID, fromMe: valor, remote: {_serialized: LID}}});
    await run('fm_store_' + nome, {msgs: {[ID]: m}}, ler);
    await run('fm_busca_' + nome, {remotas: {[ID]: m}}, ler);
  }
  await run('conta_ler_store', {conta: '551193333444@c.us', msgs: {[ID]: msg()}}, ler);
  await run('conta_ler_busca', {conta: '551193333444@c.us', remotas: {[ID]: msg()}}, ler);
  await run('cai_ler', {remotas: {[ID]: msg()}, cai: 'ler'}, ler);
  await run('muda_ler', {remotas: {[ID]: msg()}, muda: 'ler'}, ler);
  await run('cai_gerar', {cai: 'gerar'}, ger);
  await run('cai_enviar', {cai: 'enviar'}, env);
  const W = await run('tardio', {atraso: 80}, Object.assign({}, env, {limite_ms: 10}));
  await dorme(150); out.tardio_depois = W.tardias.length;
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

    def recusa(self, nome):
        self.assertIs(self.out[nome].get("enviado"), False, (nome, self.out[nome]))
        self.assertEqual(self.out[nome + "_n"], 0, nome)

    def test_caminho_normal_e_opcoes_sem_efeito_acessorio(self):
        self.assertIs(self.out["ok"]["enviado"], True)
        opt = self.out["ok_opt"]
        self.assertIs(opt["linkPreview"], False, "a previa de link faz chamada de rede antes do disparo")
        self.assertIs(opt["markIsRead"], False)

    def test_origem_conferida_em_toda_operacao(self):
        for nome in ("outra", "http", "sem", "parecida"):
            with self.subTest(nome):
                self.recusa("env_origem_" + nome)
                self.assertEqual(self.out["ler_origem_" + nome], {"excecao": True})
                self.assertEqual(self.out["ger_origem_" + nome], {"excecao": True})
                self.assertIs(self.out["est_origem_" + nome]["pronto"], False)

    def test_conta_malformada_chat_divergente_e_chave_inconsistente(self):
        for nome in ("letra", "conta_suja_sufixo", "conta_suja_espaco", "conta_suja_mais", "chat_outro", "sem_chave", "sem_fromstring",
                     "reserializa", "chave_remetente_texto", "chave_outro_chat"):
            with self.subTest(nome):
                self.recusa(nome)
        self.assertEqual(self.out["letra_ler"], {"excecao": True})

    def test_remetente_estritamente_booleano_nas_duas_rotas(self):
        for rota in ("store", "busca"):
            for nome in ("texto_false", "texto_true", "um", "ausente"):
                with self.subTest(rota=rota, valor=nome):
                    self.assertIs(self.out[f"fm_{rota}_{nome}"]["fromMe"], False)

    def test_identidade_nas_duas_rotas_de_leitura(self):
        self.assertEqual(self.out["conta_ler_store"], {"excecao": True})
        self.assertEqual(self.out["conta_ler_busca"], {"excecao": True})

    def test_autenticacao_ou_origem_perdida_durante_a_espera(self):
        for nome in ("cai_ler", "muda_ler", "cai_gerar", "cai_enviar"):
            with self.subTest(nome):
                self.assertEqual(self.out[nome], {"excecao": True})

    def test_resposta_depois_do_limite_e_excecao_e_o_disparo_nao_e_cancelado(self):
        self.assertEqual(self.out["tardio"], {"excecao": True})
        self.assertEqual((self.out["tardio_n"], self.out["tardio_depois"]), (1, 1))


# ============================================================================ 7. migracao e recuperacao
FILHO = r"""
import os, sys, sqlite3
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from radar import db
modo, alvo = sys.argv[3], Path(sys.argv[2])
real = db._conectar

def conectar(c):
    con = real(c)
    def espia(sql):
        s = " ".join(sql.split()).upper()
        if (modo == "antes_do_registro" and s.startswith("INSERT INTO SCHEMA_MIGRACOES")) or \
           (modo == "antes_do_commit" and s.startswith("COMMIT")) or \
           (modo == "antes_de_apagar_versao" and s.startswith("DELETE FROM SCHEMA_MIGRACOES")):
            os._exit(9)
    con.set_trace_callback(espia)
    return con

db._conectar = conectar
if modo == "antes_de_apagar_versao":
    con = conectar(alvo)
    db.reverter(con, 4)
else:
    db.abrir(alvo).close()
"""


class MigracaoR3Test(R3):
    def _v4(self, nome="copia.db") -> Path:
        caminho = Path(self._tmp.name) / nome
        con = sqlite3.connect(str(caminho))
        con.row_factory = sqlite3.Row
        db.migrar(con, 4)
        con.execute("INSERT INTO outbox (criado_em, origem, texto) VALUES ('2026-12-13 09:00:00','o','CORPO_SINTETICO velho')")
        con.commit()
        con.close()
        return caminho

    def _estado(self, caminho):
        con = sqlite3.connect(str(caminho))
        try:
            versao = con.execute("SELECT MAX(versao) FROM schema_migracoes").fetchone()[0]
            colunas = [c[1] for c in con.execute("PRAGMA table_info(outbox)")]
            integro = con.execute("PRAGMA integrity_check").fetchone()[0]
            linhas = con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            return versao, "entrega" in colunas, integro, linhas
        finally:
            con.close()

    def _abrir(self, caminho):
        con = db.abrir(caminho)
        con.close()

    def _filho(self, caminho, modo):
        arq = Path(self._tmp.name) / "filho.py"
        arq.write_text(FILHO, encoding="utf-8")
        r = subprocess.run([sys.executable, str(arq), str(RAIZ), str(caminho), modo], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 9, r.stderr)

    def test_processo_encerrado_entre_as_etapas(self):
        for modo in ("antes_do_registro", "antes_do_commit"):
            with self.subTest(modo):
                caminho = self._v4(f"{modo}.db")
                self._filho(caminho, modo)
                self.assertEqual(self._estado(caminho)[:2], (4, False), "ou tudo ou nada")
                self._abrir(caminho)
                self.assertEqual(self._estado(caminho), (5, True, "ok", 1))

    def test_falha_injetada_no_registro_da_versao(self):
        caminho = self._v4()
        real = db._conectar

        def negar(c):
            con = real(c)
            con.set_authorizer(lambda acao, a1, *_r: sqlite3.SQLITE_DENY if acao == sqlite3.SQLITE_INSERT and a1 == "schema_migracoes" else sqlite3.SQLITE_OK)
            return con

        with mock.patch.object(db, "_conectar", negar), self.assertRaises(sqlite3.DatabaseError):
            db.abrir(caminho)
        gc.collect()
        self.assertEqual(self._estado(caminho)[:2], (4, False))
        self._abrir(caminho)
        self.assertEqual(self._estado(caminho), (5, True, "ok", 1))

    def test_esquema_parcialmente_migrado_e_recuperado_sem_perder_identidade(self):
        caminho = self._v4()
        con = sqlite3.connect(str(caminho))
        con.execute("ALTER TABLE outbox ADD COLUMN entrega TEXT")             # ficou assim na queda do codigo anterior
        con.execute("UPDATE outbox SET entrega='relatorio:parcial:1'")
        con.commit()
        con.close()
        self._abrir(caminho)
        con = db.abrir(caminho)
        self.assertEqual(con.execute("SELECT entrega FROM outbox").fetchone()[0], "relatorio:parcial:1")
        con.close()
        self.assertEqual(self._estado(caminho)[:3], (5, True, "ok"))

    def test_versao_registrada_sem_a_coluna_e_reparada(self):
        caminho = self._v4()
        self._abrir(caminho)
        con = sqlite3.connect(str(caminho))
        con.execute("ALTER TABLE outbox DROP COLUMN entrega")                 # reversao interrompida do codigo anterior
        con.commit()
        con.close()
        self._abrir(caminho)
        self.assertEqual(self._estado(caminho)[:3], (5, True, "ok"))

    def test_reversao_interrompida_e_atomica(self):
        caminho = self._v4()
        self._abrir(caminho)
        self._filho(caminho, "antes_de_apagar_versao")
        self.assertEqual(self._estado(caminho)[:2], (5, True), "ou tudo ou nada")

    def test_reversao_e_reaplicacao_guardam_as_identidades(self):
        caminho = self._v4()
        con = db.abrir(caminho)
        con.execute("INSERT INTO outbox (criado_em, origem, texto, entrega) VALUES ('2026-12-13 09:00:00','o','CORPO novo','candidato:5')")
        con.commit()
        db.reverter(con, 4)
        con.execute("INSERT INTO outbox (criado_em, origem, texto) VALUES ('2026-12-13 09:30:00','o','gravado pelo motor antigo')")
        con.commit()
        db.migrar(con)
        self.assertEqual([r[0] for r in con.execute("SELECT entrega FROM outbox ORDER BY id")], [None, "candidato:5", None])
        con.close()
        self.assertEqual(self._estado(caminho), (5, True, "ok", 3))

    def test_backups_no_mesmo_segundo_nao_se_sobrescrevem(self):
        caminho = self._v4()
        fixo = dt.datetime(2026, 12, 14, 9, 0, 0)

        class Relogio(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return fixo

        with mock.patch.object(db.dt, "datetime", Relogio):
            a = db.backup(caminho, motivo="pre-migracao")
            con = sqlite3.connect(str(caminho))
            con.execute("DELETE FROM outbox")
            con.commit()
            con.close()
            b = db.backup(caminho, motivo="pre-migracao")
        self.assertNotEqual(a, b)
        self.assertEqual((self._estado(a)[3], self._estado(b)[3]), (1, 0), "o anterior fica como estava")

    def test_aberturas_concorrentes(self):
        arq = Path(self._tmp.name) / "abre.py"
        arq.write_text("import sys, time\nsys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nfrom radar import db\n"
                       "while time.time() < float(sys.argv[3]): pass\ndb.abrir(Path(sys.argv[2])).close()\n", encoding="utf-8")
        import time

        for rodada in range(3):
            caminho = self._v4(f"conc{rodada}.db")
            quando = str(time.time() + 1.5)
            procs = [subprocess.Popen([sys.executable, str(arq), str(RAIZ), str(caminho), quando], stderr=subprocess.PIPE, text=True)
                     for _ in range(6)]
            erros = [p.communicate(timeout=90)[1] for p in procs]
            self.assertEqual([p.returncode for p in procs], [0] * 6, erros)
            self.assertEqual(self._estado(caminho), (5, True, "ok", 1))


if __name__ == "__main__":
    unittest.main()
