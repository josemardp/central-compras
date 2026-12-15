"""S02-R5: reproducao do parecer independente sobre a S02-R4 (6845db5), achados B1 a B6, e armadilha para a mutacao que
sobreviveu (M_R4_03: contestado contra confirmado entre as testemunhas).

Tudo simulado: pagina, transporte, posse, relogio, home e banco em pasta temporaria. Telefone, ids e textos sao ficticios.
Sem WhatsApp, CDP ou auxiliar real. As falhas sao INJETADAS; nenhuma foi vista na operacao.
"""

import datetime as dt
import json
import unittest
from unittest import mock

from radar import ciclo, envio, outbox, piloto, prioridade, ranking, status, varredura
from scripts import rastrear_robos_bf as rr
from tests.test_envio_r2 import _enfileirar, _marcar_incerto
from tests.test_envio_r3 import AGORA, LID_NOVO
from tests.test_envio_r4 import R4
from tests.test_envio_seguro import CONTA, LID, AbaFalsa, aba_padrao
from tests import test_radar_fontes_e_alertas as fontes_alertas

CONTA_DIG = "550090000000"
CONTA_H = envio.hash_id(CONTA_DIG)


def _ref(texto, msg, alvo=LID):
    return {"msg": msg, "alvo_h": envio.hash_id(alvo), "hash_texto": envio.hash_texto(texto), "ent_h": envio.hash_texto(texto),
            "conta_h": CONTA_H}


def _msg_valida(aba, cid, texto, sufixo, ack=2):
    """Mensagem desta conta com id no formato real (o `mensagem` da aba falsa gera ids curtos, fora do formato)."""
    aba.chats[cid]["msgs"].append({"id": f"true_{cid}_{sufixo}", "fromMe": True, "t": int(dt.datetime.now().timestamp()),
                                   "acks": [ack], "body": texto})
    return sufixo


def _chave_rel(texto, origem="rastreador-ares"):
    return f"relatorio:{origem}:{envio.hash_texto(texto)}"


# ============================================================================ B1: um dono por entrega
class DonoDaProvaTest(R4):
    TEXTO = "CORPO_SINTETICO relatorio repetido"

    def test_item_antigo_com_a_prova_nao_e_descartado_pelo_adotado_sem_prova(self):
        """#1 adotado sem nenhum disparo; #2 antigo com prova propria confirmada (`outbox:2`), mensagem com mais de 48 h. A
        drenagem nao descarta #2 nem dispara #1: #2 fica com a entrega (enviado) e #1 sai como copia."""
        con = self.banco()
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0B1000001")
        aba.chats[LID]["msgs"][-1]["t"] -= 49 * 3600          # fora da leitura previa: so a fila decide
        a1 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=_chave_rel(self.TEXTO))
        a2 = self.legado(con, self.TEXTO)
        envio.marcar(f"outbox:{a2}", "confirmado", **_ref(self.TEXTO, suf))
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        des = {r["id"]: r["desfecho"] for r in self.linhas(con)}
        self.assertEqual((des[a1], des[a2], aba.disparos()), (envio.DESFECHO_DUPLICATA, "enviado", 0))

    def test_provas_distintas_no_adotado_e_no_antigo_bloqueiam_sem_corromper_a_confirmada(self):
        """#1 adotado e enviado (G...21 confirmada na chave); #2 antigo com tentativa propria pendente (G...22). Ambiguidade: a
        origem nao segue, #2 fica incerto e a confirmacao de #1 continua intacta."""
        con = self.banco()
        chave = _chave_rel(self.TEXTO)
        a1 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=chave)
        con.execute("UPDATE outbox SET desfecho='enviado', enviado_em=? WHERE id=?", ("2026-12-13 09:30:00", a1))
        con.commit()
        envio.marcar(chave, "confirmado", **_ref(self.TEXTO, "G0005B21"))
        a2 = self.legado(con, self.TEXTO)
        _marcar_incerto(f"outbox:{a2}", "G0005B22", self.TEXTO, ent_h=envio.hash_texto(self.TEXTO), conta_h=CONTA_H)
        bloqueio = outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave)
        self.assertIsNotNone(bloqueio)
        self.assertTrue(envio.e_incerto(bloqueio[1]), bloqueio)
        st = envio.situacao(chave)
        self.assertEqual((st["estado"], st["msg"]), ("confirmado", "G0005B21"))
        des = {r["id"]: r["desfecho"] for r in self.linhas(con)}
        self.assertEqual((des[a1], des[a2]), ("enviado", envio.DESFECHO_INCERTO))

    def test_item_ja_encerrado_nao_rouba_a_vez(self):
        """#1 antigo vencido (sem prova) e #2 antigo pendente: #2 e entregue; #1 continua como estava."""
        con = self.banco()
        a1 = self.legado(con, self.TEXTO, desfecho="expirado_ttl")
        a2 = self.legado(con, self.TEXTO)
        aba = aba_padrao()
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        des = {r["id"]: r["desfecho"] for r in self.linhas(con)}
        self.assertEqual((des[a1], des[a2], aba.disparos()), ("expirado_ttl", "enviado", 1))

    def test_copia_descartada_nao_vira_segundo_enviado(self):
        """Corrida: a copia ja foi descartada e chega uma confirmacao atrasada para ela. Continua descartada."""
        con = self.banco()
        a2 = self.legado(con, self.TEXTO, desfecho=envio.DESFECHO_DUPLICATA)
        row = con.execute("SELECT * FROM outbox WHERE id=?", (a2,)).fetchone()
        outbox._gravar_resultado(con, row, True, "[confirmado] confirmacao atrasada")
        self.assertEqual(self.desfechos(con), [envio.DESFECHO_DUPLICATA])


# ============================================================================ B2: alerta: e candidato: sem item na fila
class EquivalenciaSemFilaTest(R4):
    TEXTO = "CORPO_SINTETICO alerta sem fila"

    def chave_v(self):
        return f"alerta:7:{envio.hash_texto(self.TEXTO)}"

    def test_tentativa_da_varredura_sem_fila_bloqueia_o_candidato(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        _marcar_incerto(self.chave_v(), "G0002A01", self.TEXTO, ent_h=envio.hash_texto(self.TEXTO), conta_h=CONTA_H)
        aba = aba_padrao()
        with self.canal(aba):
            self.entregar_alerta(con, self.TEXTO, oferta_id=7, cid=10)
        self.assertEqual(aba.disparos(), 0)

    def test_confirmacao_da_varredura_fora_da_leitura_previa_vale_para_o_candidato(self):
        """A varredura confirmou sem item na fila; a mensagem ja nao aparece na leitura do chat (mais de 48 h)."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        with self.canal(aba):
            ok, info = envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.chave_v())
            self.assertTrue(ok, info)
            for m in aba.chats[LID]["msgs"]:
                m["t"] -= 49 * 3600
            self.entregar_alerta(con, self.TEXTO, oferta_id=7, cid=10)
        self.assertEqual(aba.disparos(), 1)

    def test_tentativa_do_candidato_sem_fila_bloqueia_a_varredura(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        _marcar_incerto("candidato:10", "G0002C01", self.TEXTO, ent_h=envio.hash_texto(self.TEXTO), conta_h=CONTA_H)
        aba = aba_padrao()
        with self.canal(aba):
            bloqueio = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=self.chave_v(), oferta_id=7)
            ok, info = bloqueio if bloqueio else envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.chave_v())
        self.assertFalse(ok)
        self.assertEqual(aba.disparos(), 0, info)


# ============================================================================ B3: leitura previa em todos os chats proprios
class LeituraTodosOsChatsTest(R4):
    TEXTO = "CORPO_SINTETICO no outro chat proprio"

    def test_mensagem_igual_no_chat_cus_e_vista_quando_o_alvo_e_o_lid(self):
        aba = aba_padrao().chat(CONTA, "Voce", t=100)          # o lid (t=200) e o escolhido para o disparo
        _msg_valida(aba, CONTA, self.TEXTO, "3EB0B3000001")
        with envio.chave("relatorio:b3:1"):
            ok, info = self.enviar(aba, self.TEXTO)
        self.assertEqual((ok, aba.disparos()), (True, 0), info)

    def test_falha_da_leitura_em_qualquer_chat_proprio_nao_dispara(self):
        aba = aba_padrao().chat(CONTA, "Voce", t=100)
        original = aba.js

        def js(a):
            if a["op"] == "recentes" and a["id"] == CONTA:
                return None
            return original(a)

        aba.js = js
        with envio.chave("relatorio:b3:2"):
            ok, info = self.enviar(aba, self.TEXTO)
        self.assertFalse(ok)
        self.assertEqual((envio.codigo(info), aba.disparos()), (envio.SESSAO, 0))


# ============================================================================ B4: heranca em varios saltos
class HerancaEmCadeiaTest(R4):
    TEXTO = "CORPO_SINTETICO cadeia de heranca"

    def test_reivindicacao_percorre_a_cadeia_inteira(self):
        ent_h = envio.hash_texto(self.TEXTO)
        k_v = f"alerta:7:{ent_h}"
        _marcar_incerto("outbox:1", "G0004C01", self.TEXTO, ent_h=ent_h, conta_h=CONTA_H)
        self.assertTrue(envio.herdar(k_v, "outbox:1", ent_h))
        self.assertTrue(envio.herdar("candidato:10", k_v, ent_h))
        for k in ("outbox:1", k_v, "candidato:10"):
            with self.subTest(k):
                self.assertIsNone(envio.msg_reivindicada(k, "G0004C01", envio.hash_id(LID)))
        self.assertEqual(envio.msg_reivindicada("candidato:99", "G0004C01", envio.hash_id(LID)), "outbox:1")

    def test_reconciliacao_confirma_as_tres_chaves(self):
        ent_h = envio.hash_texto(self.TEXTO)
        k_v = f"alerta:7:{ent_h}"
        aba = aba_padrao()
        suf = self.na_aba(aba, self.TEXTO, ack=2)
        _marcar_incerto("outbox:1", suf, self.TEXTO, ent_h=ent_h, conta_h=CONTA_H)
        envio.herdar(k_v, "outbox:1", ent_h)
        envio.herdar("candidato:10", k_v, ent_h)
        with self.canal(aba):
            res = rr.reconciliar_incertos()
        self.assertEqual({r["chave"]: r["estado"] for r in res},
                         {"outbox:1": "confirmado", k_v: "confirmado", "candidato:10": "confirmado"}, res)


# ============================================================================ B5: contestado legado e compactacao
class ContestadoLegadoTest(R4):
    TEXTO = "CORPO_SINTETICO contestado sem conta"
    CHAVE = "relatorio:b5:1"

    def test_registro_sem_conta_revalidado_ao_vivo_destrava_a_fila(self):
        con = self.banco()
        aba = aba_padrao()
        suf = self.na_aba(aba, self.TEXTO, ack=2)
        self.registro_r1(self.CHAVE, suf, self.TEXTO)                 # S02-R1: sem conta_h
        oid = _enfileirar(con, self.TEXTO, "[incerto] x", entrega=self.CHAVE)
        nova = AbaFalsa().chat(LID_NOVO, "Voce", t=1)
        nova.lid = LID_NOVO
        with self.canal(nova):
            envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.CHAVE)
        self.assertEqual(envio.situacao(self.CHAVE)["estado"], envio.CONTESTADO)
        with self.canal(aba):
            rr.reconciliar_incertos()
        st = envio.situacao(self.CHAVE)
        self.assertEqual((st["estado"], st.get("conta_h")), ("confirmado", CONTA_H))
        self.assertEqual(outbox.aplicar_reconciliacao(con, []), [oid])
        self.assertEqual(aba.disparos() + nova.disparos(), 0)

    def _r1_na_fila(self, con, aba):
        suf = self.na_aba(aba, self.TEXTO, ack=2)
        self.registro_r1(self.CHAVE, suf, self.TEXTO)                 # S02-R1: sem conta_h
        return _enfileirar(con, self.TEXTO, "[incerto] x", entrega=self.CHAVE)

    def test_contestado_sem_conta_revalidado_pela_propria_origem_destrava_a_fila(self):
        """O mesmo, mas quem le ao vivo e a nova chamada da origem (nao a reconciliacao)."""
        con = self.banco()
        aba = aba_padrao()
        oid = self._r1_na_fila(con, aba)
        nova = AbaFalsa().chat(LID_NOVO, "Voce", t=1)
        nova.lid = LID_NOVO
        with self.canal(nova):
            envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.CHAVE)
        with self.canal(aba):
            ok, info = envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.CHAVE)
        self.assertTrue(ok, info)
        self.assertEqual(outbox.aplicar_reconciliacao(con, []), [oid])
        self.assertEqual(aba.disparos() + nova.disparos(), 0)

    def test_confirmado_sem_conta_lido_ao_vivo_passa_a_carregar_a_conta(self):
        """Registro da S02-R1 (sem conta) confirmado ao vivo pela origem: a fila deixa de ficar presa no incerto."""
        con = self.banco()
        aba = aba_padrao()
        oid = self._r1_na_fila(con, aba)
        with self.canal(aba):
            ok, info = envio.chamar(rr.enviar_whatsapp, self.TEXTO, self.CHAVE)
        self.assertTrue(ok, info)
        self.assertEqual((envio.situacao(self.CHAVE).get("conta_h"), outbox.aplicar_reconciliacao(con, [])), (CONTA_H, [oid]))
        self.assertEqual(aba.disparos(), 0)

    def test_compactacao_preserva_contestado_antigo(self):
        antigo = dt.datetime.now() - dt.timedelta(days=31)
        with mock.patch.object(envio, "_agora", lambda: antigo):
            envio.marcar(self.CHAVE, "confirmado", **_ref(self.TEXTO, "G0005C01"))
            envio.marcar(self.CHAVE, envio.CONTESTADO, visto_conta_h=CONTA_H, **_ref(self.TEXTO, "G0005C01"))
        envio._compactar()
        self.assertEqual(envio.situacao(self.CHAVE)["estado"], envio.CONTESTADO)
        diario = [r["estado"] for r in envio._ler_registros() if r["chave"] == self.CHAVE]
        sombra = [r["estado"] for r in envio._sombra_ler(self.CHAVE)]
        self.assertEqual((diario[-1:], sombra[-1:]), ([envio.CONTESTADO], [envio.CONTESTADO]))

    def test_contestado_prevalece_sobre_confirmado_em_qualquer_testemunha(self):
        """M_R4_03: uma testemunha diz confirmado e a outra contestado (nos dois sentidos): vale o contestado."""
        ref = _ref(self.TEXTO, "G0005D01")
        for so_em in ("sombra", "diario"):
            with self.subTest(so_em):
                self.limpar_diario()
                envio.marcar(self.CHAVE, "confirmado", **ref)
                reg = {"ts": envio.marca_tempo(), "chave": self.CHAVE, "estado": envio.CONTESTADO, "visto_conta_h": CONTA_H, **ref}
                if so_em == "sombra":
                    envio._sombra_gravar(reg)
                else:
                    with (self.pasta() / envio.ARQ_DIARIO).open("a", encoding="utf-8") as f:
                        f.write(json.dumps(reg) + "\n")
                self.assertEqual(envio.situacao(self.CHAVE)["estado"], envio.CONTESTADO)


# ============================================================================ B6: [duplicado] nao e falha
class DuplicadoNosConsumidoresTest(R4):
    TEXTO = "CORPO_SINTETICO ja no chat"

    @staticmethod
    def dup(_t):
        return False, "[duplicado] o mesmo conteudo ja esta no chat proprio por outra entrega; nada foi enviado"

    def test_prioridade_nao_registra_falha_nem_enfileira(self):
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        c = {"id": 10, "oferta_id": 7, "produto": "p", "classe": "ALTA", "score": 1.0, "preco_final": 10.0, "cupom": None,
             "status_cupom": "", "url": "u", "mensagem": self.TEXTO, "criado_em": "2026-12-13 09:00:00"}
        estados = []
        prioridade._entregar(con, c, "x", True, self.dup, {}, AGORA, lambda _c, estado, _m: estados.append(estado))
        estado = estados[-1]
        modos = [r[0] for r in con.execute("SELECT modo FROM alertas")]
        self.assertEqual((estado, modos, len(self.linhas(con))), ("duplicado", ["duplicado"], 0))

    def test_paineis_contam_duplicado_separado_da_falha(self):
        """Um duplicado e uma falha de verdade: o painel do piloto e o `radar status` mostram 1 falha e 1 ja no chat."""
        con = self.banco()
        for cid, canal in ((10, self.dup), (11, lambda _t: (False, "[posse_ocupada] x"))):
            c = {"id": cid, "oferta_id": cid, "produto": "p", "classe": "ALTA", "score": 1.0, "preco_final": 10.0, "cupom": None,
                 "status_cupom": "", "url": "u", "mensagem": f"{self.TEXTO} {cid}", "criado_em": "2026-12-13 09:00:00"}
            prioridade._entregar(con, c, "x", True, canal, {}, dt.datetime.now(), lambda *_a: None)
        self.assertIn("0 ok, 1 com falha, 1 ja no chat", piloto.painel(con, ranking.carregar_regras(), dt.datetime.now()))
        # sem consultar o Agendador do Windows: a leitura das tarefas tambem e simulada
        with mock.patch.object(status.agenda_windows, "estado_tarefas", lambda _nomes: {}), mock.patch("builtins.print") as saida:
            status.imprimir()
        texto = "\n".join(str(c.args[0]) for c in saida.call_args_list if c.args)
        self.assertIn("falhas 1 | ja no chat 1", texto)

    def test_enfileirar_duplicado_repetido_nao_multiplica_linhas(self):
        con = self.banco()
        for _ in range(3):
            _enfileirar(con, self.TEXTO, self.dup("")[1], entrega="relatorio:b6:1")
        self.assertEqual(self.desfechos(con), [envio.DESFECHO_DUPLICATA])

    def test_ciclo_com_duplicado_nao_conta_falha_e_drena_a_fila(self):
        con = self.banco()
        outro = "CORPO_SINTETICO pendente na fila"
        _enfileirar(con, outro, "[posse_ocupada] x", entrega=_chave_rel(outro))
        enviados = []

        def canal(t):
            if t == self.TEXTO:
                return self.dup(t)
            enviados.append(t)
            return True, "[confirmado] ok"

        from pathlib import Path
        p = Path(self._tmp.name)
        rc = ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                  montar_mensagem=lambda *a, **k: self.TEXTO, estado_path=p / "e.json", hist_path=p / "h.jsonl",
                                  enviar_zap=True, enviar_fn=canal, persistir=False, pausa_retentativa_s=-1)
        self.assertEqual(rc, 0)
        self.assertEqual((len(enviados), self.desfechos(con)), (1, ["enviado"]))


class VarreduraDuplicadoTest(unittest.TestCase):
    setUp = fontes_alertas.AlertasETudoJuntoTest.setUp
    _oferta = fontes_alertas.AlertasETudoJuntoTest._oferta

    def test_varredura_nao_registra_falha_nem_enfileira(self):
        r = varredura.processar_oferta(self.con, self._oferta(), self.cat, self.regras, DuplicadoNosConsumidoresTest.dup, fontes_alertas.AGORA)
        self.assertTrue(r["acao"].startswith("duplicado"), r["acao"])
        modos = [x[0] for x in self.con.execute("SELECT modo FROM alertas")]
        n_fila = self.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        self.assertEqual((modos, n_fila), (["duplicado"], 0))


if __name__ == "__main__":
    unittest.main()
