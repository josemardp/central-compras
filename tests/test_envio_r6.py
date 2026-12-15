"""S02-R6: reproducao do parecer independente sobre a S02-R5 (7564fb0), defeitos C1 a C4, e armadilhas para as melhorias
M1, M2 e M4 (mutacoes sobreviventes M_B1_05 e M_B6_08).

Tudo simulado: pagina, transporte, posse, relogio, home e banco em pasta temporaria. Telefone, ids e textos sao ficticios.
Sem WhatsApp, CDP ou auxiliar real. As falhas sao INJETADAS; nenhuma foi vista na operacao.
"""

import unittest
from pathlib import Path
from unittest import mock

from radar import ciclo, envio, latencia, outbox, prioridade, simulacao
from scripts import rastrear_robos_bf as rr
from tests.test_envio_r2 import _enfileirar, _marcar_incerto
from tests.test_envio_r3 import AGORA
from tests.test_envio_r4 import R4
from tests.test_envio_r5 import CONTA_H, _chave_rel, _msg_valida, _ref
from tests.test_envio_seguro import LID, aba_padrao
from tests import test_radar_prioridade as tprio


class Morte(Exception):
    """Queda do processo simulada no meio de uma gravacao."""


def _ativa(_o):
    return True, "ativa"


class Base6(R4):
    TEXTO = "CORPO_SINTETICO entrega da R6"

    def kv(self):
        return f"alerta:7:{envio.hash_texto(self.TEXTO)}"

    def ent_h(self):
        return envio.hash_texto(self.TEXTO)

    def incerto(self, chave, msg):
        _marcar_incerto(chave, msg, self.TEXTO, ent_h=self.ent_h(), conta_h=CONTA_H)

    def des(self, con):
        return {r["id"]: r["desfecho"] for r in self.linhas(con)}

    def enviados(self, con):
        return sum(1 for d in self.des(con).values() if d == "enviado")

    def alerta(self, con, entrega, erro="[tempo_esgotado] x"):
        return _enfileirar(con, self.TEXTO, erro, entrega=entrega, tipo="alerta", origem="radar-alerta", oferta_id=7, agora_dt=AGORA)

    def marcar_enviado(self, con, oid):
        con.execute("UPDATE outbox SET desfecho='enviado', enviado_em=? WHERE id=?", ("2026-12-13 09:30:00", oid))
        con.commit()


# ============================================================================ C1: a prova passa ANTES da identidade
class ProvaAntesDaIdentidadeTest(Base6):
    def montar(self, estado):
        con = self.banco()
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0A1000001")
        aba.chats[LID]["msgs"][-1]["t"] -= 49 * 3600          # fora da leitura previa: so a fila decide
        a1 = self.legado(con, self.TEXTO)
        if estado == "confirmado":
            envio.marcar(f"outbox:{a1}", "confirmado", **_ref(self.TEXTO, suf))
        else:
            self.incerto(f"outbox:{a1}", suf)
        return con, aba, a1

    def test_erro_no_diario_ao_herdar_nao_grava_identidade_nem_dispara(self):
        """Parecer C1 (A1a e A1b): OSError em `envio.herdar` deixava `entrega` gravada sem prova e a drenagem disparava."""
        for estado in ("confirmado", "pendente"):
            with self.subTest(estado):
                self.limpar_diario()
                con, aba, a1 = self.montar(estado)
                con.execute("DELETE FROM outbox WHERE id != ?", (a1,))
                with self.canal(aba), mock.patch.object(envio, "herdar", side_effect=OSError("disco cheio (simulado)")):
                    res = outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
                linha = self.linhas(con)[0]
                self.assertEqual((aba.disparos(), linha["entrega"], linha["desfecho"]), (0, None, None), res)
                with self.canal(aba):
                    outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
                self.assertEqual((aba.disparos(), self.des(con)[a1]), (0, "enviado"))
                con.execute("DELETE FROM outbox")
                con.commit()

    def test_queda_ao_herdar_e_retomada_nao_disparam(self):
        """Queda do processo no meio da passagem da prova: a retomada le a prova e nao dispara."""
        con, aba, a1 = self.montar("confirmado")
        with self.canal(aba):
            with mock.patch.object(envio, "herdar", side_effect=Morte()), self.assertRaises(Morte):
                outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
            self.assertIsNone(self.linhas(con)[0]["entrega"])
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        self.assertEqual((aba.disparos(), self.des(con)[a1]), (0, "enviado"))

    def test_heranca_que_nao_grava_e_percebida_na_releitura(self):
        """`envio.herdar` volta sem erro e sem gravar: a releitura percebe e nada muda nem sai."""
        con, aba, a1 = self.montar("confirmado")
        with self.canal(aba), mock.patch.object(envio, "herdar", return_value=False):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        linha = self.linhas(con)[0]
        self.assertEqual((aba.disparos(), linha["entrega"], linha["desfecho"]), (0, None, None))

    def test_erro_de_leitura_do_diario_na_adocao_bloqueia_a_origem(self):
        con, _aba, _a1 = self.montar("confirmado")
        with mock.patch.object(envio, "situacao", side_effect=PermissionError("arquivo preso (simulado)")):
            bloqueio = outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=_chave_rel(self.TEXTO))
        self.assertIsNotNone(bloqueio)
        self.assertFalse(bloqueio[0])

    def test_diario_ilegivel_depois_de_organizar_conserva_o_item(self):
        """A guarda da drenagem continua valendo quando o diario fica ilegivel entre a organizacao e o disparo."""
        con = self.banco()
        oid = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=_chave_rel(self.TEXTO))
        chamadas = []

        def canal(t):                      # canal que nao consulta o diario: so a guarda da drenagem impede a chamada
            chamadas.append(t)
            return True, "[confirmado] ok (simulado)"

        with mock.patch.object(outbox, "_resolver_chave", return_value=(_chave_rel(self.TEXTO), None)), \
                mock.patch.object(envio, "situacao", side_effect=envio.DiarioIlegivel("ilegivel (simulado)")):
            res = outbox.drenar(con, canal, agora_dt=AGORA)
        self.assertEqual(chamadas, [])
        self.assertEqual(envio.codigo(res[0][2]), envio.ANTES_ENTER, res)
        self.assertEqual(self.des(con)[oid], None)

    def test_erro_no_diario_ao_adotar_pela_origem_bloqueia(self):
        con, aba, _a1 = self.montar("confirmado")
        with mock.patch.object(envio, "herdar", side_effect=OSError("disco cheio (simulado)")):
            bloqueio = outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=_chave_rel(self.TEXTO))
        self.assertIsNotNone(bloqueio)
        self.assertFalse(bloqueio[0])
        self.assertIsNone(self.linhas(con)[0]["entrega"])


# ============================================================================ C2: um enviado por prova, prova nunca sobrescrita
class UmEnviadoPorProvaTest(Base6):
    def test_adotado_sem_prova_nao_vira_segundo_enviado_do_alerta_ja_enviado(self):
        """A2a: #1 `candidato:10` sem prova + #2 `alerta:` ja enviado com a prova. A drenagem nao marca #1 como enviado."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0A2000001")
        a1 = self.alerta(con, "candidato:10")
        a2 = self.alerta(con, self.kv())
        self.marcar_enviado(con, a2)
        envio.marcar(self.kv(), "confirmado", **_ref(self.TEXTO, suf))
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=_ativa, agora_dt=AGORA)
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=_ativa, agora_dt=AGORA)
        self.assertEqual((self.enviados(con), self.des(con)[a1], aba.disparos()), (1, envio.DESFECHO_DUPLICATA, 0))

    def test_quem_detinha_a_prova_nao_e_descartado(self):
        """A2b: #1 `candidato:10` sem prova + #2 `alerta:` pendente com a prova. #2 responde pela entrega, #1 sai."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0A2000002")
        aba.chats[LID]["msgs"][-1]["t"] -= 49 * 3600
        a1 = self.alerta(con, "candidato:10")
        a2 = self.alerta(con, self.kv())
        self.incerto(self.kv(), suf)
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=_ativa, agora_dt=AGORA)
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=_ativa, agora_dt=AGORA)
        des = self.des(con)
        self.assertEqual((des[a1], des[a2], aba.disparos()), (envio.DESFECHO_DUPLICATA, "enviado", 0))

    def test_queda_depois_de_copiar_a_prova_mantem_quem_a_tinha_antes(self):
        """A2b com queda logo depois da copia: as duas chaves mostram a prova, mas so `alerta:` a tinha de origem. O item dela
        continua dono; o outro sai como copia."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0A2000003")
        aba.chats[LID]["msgs"][-1]["t"] -= 49 * 3600
        a1 = self.alerta(con, "candidato:10")
        a2 = self.alerta(con, self.kv())
        self.incerto(self.kv(), suf)
        self.assertTrue(envio.herdar("candidato:10", self.kv(), self.ent_h()))
        dono, bloqueio = outbox._organizar(con, "candidato:10", self.TEXTO, "alerta", "radar-alerta", 7)
        self.assertEqual((dono, bloqueio), (a2, None))
        self.assertEqual(self.des(con)[a1], envio.DESFECHO_DUPLICATA)

    def test_prova_sem_mensagem_copiada_de_chave_em_chave_e_uma_so(self):
        """Disparo sem desfecho e sem id de mensagem em `alerta:`: passa para `candidato:10` e continua sendo uma prova so,
        na primeira e na segunda adocao (sem falsa ambiguidade)."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        envio.marcar(self.kv(), "incerto", alvo_h=envio.hash_id(LID), hash_texto=self.ent_h(), ent_h=self.ent_h(), conta_h=CONTA_H)
        for _vez in range(2):
            self.assertIsNone(outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7))
        self.assertTrue(envio.pendente("candidato:10"))

    def test_reconciliacao_nao_promove_copia_de_entrega_ja_enviada(self):
        """A3: #1 `candidato:10` incerto sem prova + #2 `alerta:` ja enviado com a prova confirmada."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        a1 = self.alerta(con, "candidato:10", erro="[incerto] x")
        a2 = self.alerta(con, self.kv())
        self.marcar_enviado(con, a2)
        envio.marcar(self.kv(), "confirmado", **_ref(self.TEXTO, "G000A301"))
        self.assertEqual(self.des(con)[a1], envio.DESFECHO_INCERTO)
        marcados = outbox.aplicar_reconciliacao(con)
        self.assertEqual((marcados, self.enviados(con)), ([], 1))

    def test_item_antigo_ja_enviado_continua_dono_da_entrega(self):
        """A7: #1 antigo ja enviado (`outbox:1` com a prova) + #2 adotado pendente com a mesma prova na chave."""
        con = self.banco()
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0A7000001")
        a1 = self.legado(con, self.TEXTO, desfecho="enviado", enviado="2026-12-13 09:00:00")
        envio.marcar(f"outbox:{a1}", "confirmado", **_ref(self.TEXTO, suf))
        a2 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=_chave_rel(self.TEXTO))
        envio.marcar(_chave_rel(self.TEXTO), "confirmado", **_ref(self.TEXTO, suf))
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        self.assertEqual((self.enviados(con), self.des(con)[a2], aba.disparos()), (1, envio.DESFECHO_DUPLICATA, 0))


class DuasProvasTest(Base6):
    def test_confirmada_nao_e_sobrescrita_por_pendente_de_chave_equivalente(self):
        """A4, com e sem item antigo: `candidato:10` confirmada e `alerta:` incerta com outra mensagem. Bloqueia e nada muda."""
        for com_legado in (False, True):
            with self.subTest(com_legado=com_legado):
                self.limpar_diario()
                con = self.banco()
                con.execute("DELETE FROM outbox")
                con.execute("DELETE FROM candidatos_alerta")
                con.commit()
                self.candidato(con, 10, 7, self.TEXTO)
                envio.marcar("candidato:10", "confirmado", **_ref(self.TEXTO, "G000A401"))
                self.incerto(self.kv(), "G000A402")
                if com_legado:
                    self.legado(con, self.TEXTO, tipo="alerta", origem="radar-alerta", oferta_id=7)
                bloqueio = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
                self.assertIsNotNone(bloqueio)
                self.assertTrue(envio.e_incerto(bloqueio[1]), bloqueio)
                st = envio.situacao("candidato:10")
                self.assertEqual((st["estado"], st["msg"]), ("confirmado", "G000A401"))

    def test_herdar_nunca_sobrescreve_prova_registrada(self):
        envio.marcar("candidato:10", "confirmado", **_ref(self.TEXTO, "G000A403"))
        self.incerto(self.kv(), "G000A404")
        self.assertFalse(envio.herdar("candidato:10", self.kv(), self.ent_h()))
        st = envio.situacao("candidato:10")
        self.assertEqual((st["estado"], st["msg"]), ("confirmado", "G000A403"))

    def test_duas_provas_entre_chaves_equivalentes_sem_item_na_fila_bloqueiam(self):
        """A5a: `candidato:10` e `alerta:` com mensagens diferentes, fila vazia."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        envio.marcar("candidato:10", "confirmado", **_ref(self.TEXTO, "G000A501"))
        envio.marcar(self.kv(), "confirmado", **_ref(self.TEXTO, "G000A502"))
        bloqueio = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega="candidato:10", oferta_id=7)
        self.assertIsNotNone(bloqueio)
        self.assertTrue(envio.e_incerto(bloqueio[1]), bloqueio)

    def test_duas_provas_em_outras_chaves_bloqueiam_a_chave_sem_prova(self):
        """A5b: `candidato:10` sem prova, `candidato:11` e `alerta:` com mensagens diferentes. Nada e herdado nem disparado."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        self.candidato(con, 11, 7, self.TEXTO)
        envio.marcar("candidato:11", "confirmado", **_ref(self.TEXTO, "G000A511"))
        self.incerto(self.kv(), "G000A512")
        aba = aba_padrao()
        with self.canal(aba):
            self.entregar_alerta(con, self.TEXTO, oferta_id=7, cid=10)
        self.assertEqual(aba.disparos(), 0)
        self.assertIsNone(envio.situacao("candidato:10"))

    def test_ambiguidade_sem_adotado_nao_descarta_quem_tem_a_prova(self):
        """A6: a chave tem G...601 no diario sem item adotado; #1 antigo com G...601 e #2 antigo com G...602. Nenhum e descartado."""
        con = self.banco()
        aba = aba_padrao()
        chave = _chave_rel(self.TEXTO)
        envio.marcar(chave, "confirmado", **_ref(self.TEXTO, "G000A601"))
        a1 = self.legado(con, self.TEXTO)
        a2 = self.legado(con, self.TEXTO)
        envio.marcar(f"outbox:{a1}", "confirmado", **_ref(self.TEXTO, "G000A601"))
        envio.marcar(f"outbox:{a2}", "confirmado", **_ref(self.TEXTO, "G000A602"))
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        des = self.des(con)
        self.assertEqual((des[a1], des[a2], aba.disparos()), (envio.DESFECHO_INCERTO, envio.DESFECHO_INCERTO, 0))

    def test_adotado_sem_prova_sai_e_o_antigo_com_prova_fica_com_a_entrega(self):
        """Armadilha da mutacao sobrevivente M_B1_05: so a adocao pela origem, sem drenar."""
        con = self.banco()
        chave = _chave_rel(self.TEXTO)
        a1 = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=chave)
        a2 = self.legado(con, self.TEXTO)
        envio.marcar(f"outbox:{a2}", "confirmado", **_ref(self.TEXTO, "G000B105"))
        self.assertIsNone(outbox.adotar_legado(con, texto=self.TEXTO, origem="rastreador-ares", tipo="relatorio", entrega=chave))
        linhas = {r["id"]: r for r in self.linhas(con)}
        self.assertEqual((linhas[a1]["desfecho"], linhas[a2]["entrega"], linhas[a2]["desfecho"]), (envio.DESFECHO_DUPLICATA, chave, None))
        self.assertEqual(envio.situacao(chave)["msg"], "G000B105")


# ============================================================================ C3: a copia descartada so absorve [duplicado]
class CopiaDescartadaNaoEngoleFalhaTest(Base6):
    def montar(self):
        con = self.banco()
        chave = _chave_rel(self.TEXTO)
        a1 = _enfileirar(con, self.TEXTO, "[duplicado] x", entrega=chave)
        self.assertEqual(self.des(con)[a1], envio.DESFECHO_DUPLICATA)
        return con, chave, a1

    def test_falha_comum_depois_de_copia_descartada_volta_para_a_fila(self):
        """P1a."""
        con, chave, a1 = self.montar()
        novo = _enfileirar(con, self.TEXTO, "[sessao_indisponivel] fora", entrega=chave)
        self.assertNotEqual(novo, a1)
        self.assertEqual([r["id"] for r in outbox.pendentes(con, agora_dt=AGORA)], [novo])

    def test_incerto_depois_de_copia_descartada_fica_rastreado(self):
        """P1b."""
        con, chave, a1 = self.montar()
        novo = _enfileirar(con, self.TEXTO, "[incerto] sem confirmacao", entrega=chave)
        self.assertNotEqual(novo, a1)
        self.assertEqual(self.des(con)[novo], envio.DESFECHO_INCERTO)

    def test_duplicado_repetido_continua_sem_multiplicar_linhas(self):
        con, chave, a1 = self.montar()
        self.assertEqual(_enfileirar(con, self.TEXTO, "[duplicado] de novo", entrega=chave), a1)
        self.assertEqual(len(self.linhas(con)), 1)


# ============================================================================ C4: so ha [duplicado] com aceite do servico
class LeituraPreviaSemAceiteTest(Base6):
    def chamar(self, aba, chave="candidato:70"):
        with self.canal(aba):
            return envio.chamar(rr.enviar_whatsapp, self.TEXTO, chave)

    def test_mensagem_com_erro_no_servico_e_ignorada(self):
        """P2b: `ack=-1` (a mensagem nao saiu), com id fora do formato e com id valido. A entrega segue e sai uma vez."""
        for formato in ("curto", "valido"):
            with self.subTest(formato):
                self.limpar_diario()
                aba = aba_padrao()
                if formato == "curto":
                    self.na_aba(aba, self.TEXTO, ack=-1)
                else:
                    _msg_valida(aba, LID, self.TEXTO, "3EB0C4000001", ack=-1)
                ok, info = self.chamar(aba)
                self.assertNotEqual(envio.codigo(info), envio.DUPLICADO, info)
                self.assertEqual((ok, aba.disparos()), (True, 1), info)

    def test_sem_aceite_e_de_outra_entrega_fica_incerto_e_nao_e_descartado(self):
        for formato in ("curto", "reivindicada"):
            with self.subTest(formato):
                self.limpar_diario()
                aba = aba_padrao()
                if formato == "curto":
                    self.na_aba(aba, self.TEXTO, ack=0)
                else:
                    suf = _msg_valida(aba, LID, self.TEXTO, "3EB0C4000002", ack=0)
                    self.incerto("candidato:71", suf)
                ok, info = self.chamar(aba)
                self.assertFalse(ok)
                self.assertTrue(envio.e_incerto(info), info)
                self.assertEqual(aba.disparos(), 0)

    def test_com_aceite_e_de_outra_entrega_continua_duplicado(self):
        aba = aba_padrao()
        suf = _msg_valida(aba, LID, self.TEXTO, "3EB0C4000003", ack=2)
        envio.marcar("candidato:72", "confirmado", **_ref(self.TEXTO, suf))
        ok, info = self.chamar(aba)
        self.assertEqual((ok, envio.codigo(info), aba.disparos()), (False, envio.DUPLICADO, 0))


# ============================================================================ M1, M2 e M4 (M_B6_08)
class DuplicadoNaoEFalhaTest(Base6):
    @staticmethod
    def dup(_t):
        return False, "[duplicado] o conteudo ja estava no chat (simulado)"

    def test_latencia_nao_conta_duplicado_como_falha(self):
        """M1: relatorio do ciclo e item da fila que voltam `[duplicado]`."""
        con = self.banco()
        p = Path(self._tmp.name)
        ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                             montar_mensagem=lambda *a, **k: self.TEXTO, estado_path=p / "e.json", hist_path=p / "h.jsonl",
                             enviar_zap=True, enviar_fn=self.dup, persistir=False, pausa_retentativa_s=-1)
        _enfileirar(con, f"{self.TEXTO} fila", "[tempo_esgotado] x", entrega=_chave_rel(f"{self.TEXTO} fila"))
        outbox.drenar(con, self.dup, agora_dt=AGORA)
        eventos = [r for r in latencia.ler() if r.get("evento") in ("envio_relatorio", "envio_fila")]
        self.assertEqual(len(eventos), 2, eventos)
        self.assertEqual(latencia.analisar(con)["envios_com_falha"], 0)

    def test_simulacao_tem_rotulo_proprio_para_duplicado(self):
        """M4 (M_B6_08)."""
        rot = simulacao.ROTULO.get("duplicado") or ""
        self.assertTrue(rot)
        self.assertNotIn("FALHA", rot)


class VagaDevolvidaTest(tprio.Base):
    def test_duplicado_devolve_a_vaga_da_varredura(self):
        """M2: com teto de 1 alerta por varredura, o primeiro candidato volta `[duplicado]`; o segundo usa a vaga."""
        r = tprio.regras(real=True, max_total_por_ciclo=1)
        r.setdefault("piloto", {})["ativo"] = False
        alto = self.cand(produto="a", score=90, r=r)
        medio = self.cand(produto="b", score=75, r=r)
        enviados = []

        def canal(t):
            if "score 90" in t:
                return False, "[duplicado] o conteudo ja estava no chat (simulado)"
            enviados.append(t)
            return True, "[confirmado] ok (simulado)"

        prioridade.despachar(self.con, r, canal, tprio.AGORA)
        e = self.estados()
        self.assertEqual((e[alto][0], e[medio][0], len(enviados)), ("duplicado", "enviado", 1))


if __name__ == "__main__":
    unittest.main()
