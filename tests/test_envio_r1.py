"""S02-R1: reproducao dos achados da revisao independente do Codex sobre a S02 (7ae9949), antes e depois da correcao.

Cada classe corresponde a um item do roteiro S02-R1. Os cenarios usam a mesma aba falsa de test_envio_seguro (que responde as
operacoes da S02 e da S02-R1), pasta privada temporaria, relogio simulado e transporte falso. Sem WhatsApp real, sem CDP real.
Rodados contra 7ae9949 (codigo da S02), estes testes falham; contra a S02-R1, passam. Telefone, ids e textos sao ficticios.
"""

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from radar import ativacao, ciclo, db, envio, outbox, varredura
from scripts import rastrear_robos_bf as rr
from tests.test_envio_seguro import LID, MARCADORES_PROIBIDOS, Base, PaginaFalsa, aba_padrao, playwright_falso

HOMONIMO = "551191111222@c.us"
MARCADOR_AUXILIAR = "SESSAO_ALHEIA_MARCADOR_SINTETICO"
AGORA = dt.datetime(2026, 12, 13, 10, 0)


def _hash_id(valor):
    return getattr(envio, "hash_id", lambda v: "sem-hash-id")(valor)


def _posse_valida(cmd, **_k):
    """Resposta do zap-posse.py real para `pegar`/`soltar` desta execucao."""
    quem = cmd[cmd.index("--quem") + 1]
    if "pegar" in cmd:
        return subprocess.CompletedProcess(cmd, 0, stdout=f"ok: posse do zap josemardp com '{quem}' ate 13/12 21:00 (renove antes)", stderr="")
    return subprocess.CompletedProcess(cmd, 0, stdout="ok: zap josemardp livre", stderr="")


# ============================================================================ 1. posse e privacidade
class PosseTest(Base):
    def setUp(self):
        super().setUp()
        self._p_pegar.stop()          # aqui a posse e a REAL (_adquirir_posse_zap), com o auxiliar simulado
        self._p_soltar.stop()

    def test_auxiliar_de_posse_ausente_nao_toca_na_aba(self):
        aba = aba_padrao()
        ok, info = self.enviar(aba)     # ZAP_POSSE_PY aponta para arquivo inexistente (Base)
        self.assertFalse(ok, info)
        self.assertEqual(envio.codigo(info), envio.POSSE)
        self.assertEqual(sum(aba.acoes.values()), 0, "nenhuma acao na aba sem posse")
        self.assertEqual(aba.chats[LID]["msgs"], [])

    def test_recusa_tempo_esgotado_retorno_invalido_e_erro_nao_dao_posse_nem_vazam_saida(self):
        casos = {
            "recusa": subprocess.CompletedProcess([], 2, stdout=f"RECUSADO: o zap esta com '{MARCADOR_AUXILIAR}'", stderr=""),
            "retorno_invalido_ok_curto": subprocess.CompletedProcess([], 0, stdout="ok", stderr=""),
            "retorno_de_outra_sessao": subprocess.CompletedProcess([], 0, stdout=f"ok: posse do zap josemardp com '{MARCADOR_AUXILIAR}' ate", stderr=""),
            "erro_de_uso": subprocess.CompletedProcess([], 1, stdout="", stderr=f"falha {MARCADOR_AUXILIAR}"),
            "tempo_esgotado": subprocess.TimeoutExpired("python", 15),
            "nao_executou": OSError(f"sem python {MARCADOR_AUXILIAR}"),
        }
        for nome, efeito in casos.items():
            with self.subTest(nome):
                aba = aba_padrao()
                kw = {"side_effect": efeito} if isinstance(efeito, BaseException) else {"return_value": efeito}
                with mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)), mock.patch.object(rr.subprocess, "run", **kw), \
                        mock.patch.object(rr, "ESPERA_POSSE_S", 0.0):
                    ok_posse, motivo = rr._adquirir_posse_zap("central-compras: teste [1-abc]", espera_max_s=0, intervalo_s=0)
                    ok, info = self.enviar(aba)
                self.assertFalse(ok_posse, nome)
                self.assertNotIn(MARCADOR_AUXILIAR, motivo)
                self.assertFalse(ok, info)
                self.assertNotIn(MARCADOR_AUXILIAR, info)
                self.assertEqual(sum(aba.acoes.values()), 0, f"{nome}: nenhuma acao na aba")

    def test_so_solta_a_posse_adquirida_por_esta_execucao(self):
        chamadas = []

        def run(cmd, **k):
            chamadas.append((cmd[2], cmd[cmd.index("--quem") + 1]))
            return _posse_valida(cmd, **k)

        with mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)), mock.patch.object(rr.subprocess, "run", side_effect=run):
            self.assertTrue(self.enviar(aba_padrao())[0])
            self.assertTrue(self.enviar(aba_padrao(), "CORPO_SINTETICO segundo")[0])
        self.assertEqual([c[0] for c in chamadas], ["pegar", "soltar", "pegar", "soltar"])
        self.assertEqual(chamadas[0][1], chamadas[1][1], "solta com a mesma identidade que pegou")
        self.assertNotEqual(chamadas[0][1], chamadas[2][1], "cada execucao tem identidade propria: uma nao solta a posse da outra")

    def test_posse_recusada_nao_solta_nada(self):
        chamadas = []

        def run(cmd, **_k):
            chamadas.append(cmd[2])
            return subprocess.CompletedProcess(cmd, 2, stdout="RECUSADO", stderr="")

        aba = aba_padrao()
        with mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)), mock.patch.object(rr.subprocess, "run", side_effect=run), \
                mock.patch.object(rr, "ESPERA_POSSE_S", 0.0):
            ok, info = self.enviar(aba)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.POSSE)
        self.assertEqual(sum(aba.acoes.values()), 0)
        self.assertNotIn("soltar", chamadas)


# ============================================================================ 2. destino e foco
class DestinoEFocoTest(Base):
    def _assert_terceiro_intocado(self, aba, rascunho_antes=()):
        self.assertEqual(aba.chats[HOMONIMO]["rascunho"], list(rascunho_antes), "nada fica nem some na caixa de terceiro")
        self.assertEqual(self.saidas(aba, HOMONIMO), [], "nada sai na conversa de terceiro")
        self.assertEqual(aba.acoes["limpar"], 0, "nenhuma limpeza global")
        self.assertEqual(aba.acoes["teclado"], 0, "nenhuma tecla global")

    def test_troca_para_terceiro_antes_de_digitar_e_nova_tentativa(self):
        """Achado A1: trocar a conversa ao voltar de mensagens(), antes de digitar, deixava rascunho no chat de terceiro; a
        nova tentativa chegava a devolver sucesso sem retirar esse rascunho."""
        aba = aba_padrao()

        def para_terceiro(a):
            a.ativo = HOMONIMO

        aba.ganchos.update({"mensagens": para_terceiro, "gerar_id": para_terceiro, "enviar": para_terceiro})
        with envio.chave("relatorio:a1"):
            r1 = self.enviar(aba, tentativas=1)
            r2 = self.enviar(aba, tentativas=1)
        self._assert_terceiro_intocado(aba)
        self.assertTrue(r1[0] and r2[0], (r1, r2))
        self.assertEqual(len(self.saidas(aba, LID)), 1, "uma mensagem no chat proprio, nenhuma repeticao")

    def test_rascunho_alheio_e_troca_logo_depois_do_registro_antes_da_tecla(self):
        """Achado A2: com rascunho no chat de terceiro e troca logo apos gravar o estado no diario, o Enter global enviava o
        rascunho alheio."""
        aba = aba_padrao()
        aba.chats[HOMONIMO]["rascunho"] = ["RASCUNHO_ALHEIO_SINTETICO"]
        marcar_original = envio.marcar

        def marcar_e_trocar(ch, estado, **campos):
            marcar_original(ch, estado, **campos)
            if estado in ("enter", "tentativa"):
                aba.ativo = HOMONIMO

        with mock.patch.object(envio, "marcar", side_effect=marcar_e_trocar):
            ok, info = self.enviar(aba, tentativas=1)
        self._assert_terceiro_intocado(aba, ["RASCUNHO_ALHEIO_SINTETICO"])
        self.assertTrue(ok, info)
        self.assertEqual([m["body"] for m in self.saidas(aba, LID)], ["CORPO_SINTETICO linha 1\n*negrito* linha 2"])

    def test_troca_durante_texto_multilinha(self):
        aba = aba_padrao()
        texto = "\n".join(f"CORPO_SINTETICO linha {i}" for i in range(20))
        inserir_original = aba.inserir

        def inserir_e_trocar(t):
            inserir_original(t)
            if aba.acoes["digitar"] == 3:
                aba.ativo = HOMONIMO

        aba.inserir = inserir_e_trocar
        for op in ("estado", "chats", "gerar_id", "enviar", "msg"):
            aba.ganchos[op] = lambda a: setattr(a, "ativo", HOMONIMO)
        ok, info = self.enviar(aba, texto, tentativas=1)
        self._assert_terceiro_intocado(aba)
        self.assertTrue(ok, info)
        self.assertEqual(self.saidas(aba, LID)[0]["body"], texto)

    def test_foco_ja_em_terceiro_com_rascunho(self):
        aba = aba_padrao()
        aba.chats[HOMONIMO]["rascunho"] = ["RASCUNHO_ALHEIO_SINTETICO"]
        aba.ativo = HOMONIMO
        ok, info = self.enviar(aba)
        self._assert_terceiro_intocado(aba, ["RASCUNHO_ALHEIO_SINTETICO"])
        self.assertTrue(ok, info)

    def test_conta_troca_no_ultimo_instante_a_ponte_recusa_sem_disparo_e_libera_nova_tentativa(self):
        """A conferencia final roda na pagina junto do disparo. Recusa ali e comprovadamente anterior ao envio: nao fica
        incerta (o item pode tentar de novo) e nada sai."""
        aba = aba_padrao()

        def troca_conta(a):
            a.conta = "551193333444@c.us"

        aba.ganchos["enviar"] = troca_conta
        with envio.chave("relatorio:troca-conta"):
            ok, info = self.enviar(aba, tentativas=1)
            self.assertEqual((ok, envio.codigo(info)), (False, envio.DESTINO_AMBIGUO))
            self.assertEqual(envio.situacao("relatorio:troca-conta")["estado"], "abortado", "recusa comprovada nao bloqueia")
            self.assertEqual(aba.disparos(), 0)
            del aba.ganchos["enviar"]
            aba.conta = "550090000000@c.us"
            ok2, info2 = self.enviar(aba, tentativas=1)
        self.assertTrue(ok2, info2)
        self.assertEqual(len(self.saidas(aba, LID)), 1)

    def test_falha_depois_do_disparo_nao_limpa_nada(self):
        aba = aba_padrao()
        aba.chats[HOMONIMO]["rascunho"] = ["RASCUNHO_ALHEIO_SINTETICO"]
        aba.chats[LID]["rascunho"] = ["RASCUNHO_PROPRIO_SINTETICO"]
        aba.enter_envia = False
        aba.ativo = HOMONIMO
        ok, info = self.enviar(aba, tentativas=3)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self._assert_terceiro_intocado(aba, ["RASCUNHO_ALHEIO_SINTETICO"])
        self.assertEqual(aba.chats[LID]["rascunho"], ["RASCUNHO_PROPRIO_SINTETICO"], "rascunho proprio preservado")
        self.assertEqual(aba.disparos(), 1)


@unittest.skipUnless(shutil.which("node"), "node nao instalado: a ponte JS nao pode ser exercitada")
class PonteJsTest(unittest.TestCase):
    """O JS REAL da ponte (rr.JS_PORTA) rodando no node contra uma wa-js falsa: confere a logica de conferencia e disparo,
    alem das respostas prontas da AbaFalsa."""

    HARNESS = r"""
const porta = %s;
const LID = '90001@lid', CONTA = '550090000000@c.us', OUTRO = '551191111222@c.us';
function wpp(o) {
  o = Object.assign({pronto: true, conta: CONTA, lid: LID, chats: [LID, OUTRO], msgs: {}, ativo: OUTRO}, o || {});
  const log = [];
  const W = {
    isReady: true, log,
    conn: {isMainReady: () => o.pronto, isAuthenticated: () => true,
           getMyUserId: () => { log.push('conta'); return {_serialized: o.conta}; }, getMyUserLid: () => ({_serialized: o.lid})},
    whatsapp: {ChatStore: {get: id => o.chats.includes(id) ? {id: {_serialized: id}} : undefined,
                           getModelsArray: () => o.chats.map(id => ({id: {_serialized: id}, t: 1}))},
               MsgStore: {get: id => o.msgs[id]},
               MsgKey: {fromString: s => ({toString: () => s, fromMe: true, remote: {_serialized: s.split('_')[1]}})}},
    chat: {getActiveChat: () => ({id: {_serialized: o.ativo}}),
           generateMessageID: async id => ({_serialized: 'true_' + id + '_3EB0ABCDEF12'}),
           getMessageById: async id => { throw Object.assign(new Error('nao achou'), {code: 'msg_not_found'}); /* como a wa-js 4.8.5: WPPError msg_not_found */ },
           sendTextMessage: async (id, texto, opt) => { log.push('disparo'); W.enviados.push({id, texto, opt});
                                                         o.msgs[opt.messageId] = {id: {_serialized: opt.messageId, fromMe: true, remote: {_serialized: id}}, ack: 1, type: 'chat', body: texto};
                                                         return {id: opt.messageId}; }},
    enviados: []};
  return W;
}
(async () => {
  const out = {};
  const env = (W, a) => { global.window = {WPP: W, location: {origin: 'https://web.whatsapp.com'}}; return porta(a); };
  let W = wpp(); out.estado = await env(W, {op: 'estado'});
  W = wpp(); out.gerar = await env(W, {op: 'gerar_id', id: LID, conta: '550090000000'});
  W = wpp(); out.gerar_terceiro = await env(W, {op: 'gerar_id', id: OUTRO, conta: '550090000000'});
  const base = {op: 'enviar', id: LID, texto: 'CORPO\nlinha 2', msg_id: 'true_' + LID + '_3EB0ABCDEF12', conta: '550090000000'};
  W = wpp(); out.ok = await env(W, base); out.ok_enviados = W.enviados;
  W = wpp({conta: '551193333444@c.us'}); out.conta = await env(W, base); out.conta_enviados = W.enviados.length;
  W = wpp(); out.terceiro = await env(W, Object.assign({}, base, {id: OUTRO, msg_id: 'true_' + OUTRO + '_3EB0ABCDEF12'})); out.terceiro_enviados = W.enviados.length;
  W = wpp({chats: [OUTRO]}); out.ausente = await env(W, base); out.ausente_enviados = W.enviados.length;
  W = wpp(); out.id_invalido = await env(W, Object.assign({}, base, {msg_id: 'true_' + OUTRO + '_3EB0ABCDEF12'})); out.id_invalido_enviados = W.enviados.length;
  W = wpp({msgs: {['true_' + LID + '_3EB0ABCDEF12']: {}}}); out.id_usado = await env(W, base); out.id_usado_enviados = W.enviados.length;
  W = wpp({pronto: false}); out.nao_pronta = await env(W, base); out.nao_pronta_enviados = W.enviados.length;
  // Nada na pagina intercala entre conferir e disparar: um evento agendado antes da chamada so roda depois do disparo.
  W = wpp(); W.log.length = 0; setTimeout(() => W.log.push('evento_da_pagina'), 0);
  await env(W, base); await new Promise(r => setTimeout(r, 5)); out.ordem = W.log.slice();
  W = wpp(); await env(W, base); out.msg = await env(W, {op: 'msg', id: base.msg_id, conta: '550090000000'}); out.msg_ausente = await env(W, {op: 'msg', id: 'true_' + LID + '_NAOEXISTE', conta: '550090000000'});
  console.log(JSON.stringify(out));
})().catch(e => { console.log(JSON.stringify({erro: String(e)})); });
"""

    def test_ponte_confere_antes_de_disparar_e_dispara_no_id(self):
        with tempfile.TemporaryDirectory() as d:
            arq = Path(d) / "ponte.js"
            arq.write_text(self.HARNESS % rr.JS_PORTA, encoding="utf-8")
            r = subprocess.run(["node", str(arq)], capture_output=True, text=True, timeout=60)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertNotIn("erro", out, out)
        self.assertEqual(out["estado"]["conta"], "550090000000@c.us")
        self.assertTrue(out["gerar"].startswith("true_90001@lid_"))
        self.assertIsNone(out["gerar_terceiro"], "nao gera id de mensagem para chat fora da identidade")
        self.assertEqual(out["ok"], {"enviado": True, "id": "true_90001@lid_3EB0ABCDEF12"})
        self.assertEqual(len(out["ok_enviados"]), 1)
        env = out["ok_enviados"][0]
        self.assertEqual(env["id"], "90001@lid")
        self.assertEqual(env["texto"], "CORPO\nlinha 2")
        self.assertEqual(env["opt"]["createChat"], False, "nunca cria conversa")
        self.assertEqual(env["opt"]["messageId"], "true_90001@lid_3EB0ABCDEF12")
        for caso, motivo in (("conta", "conta"), ("terceiro", "fora_da_identidade"), ("ausente", "chat_ausente"),
                             ("id_invalido", "id_invalido"), ("id_usado", "id_ja_usado"), ("nao_pronta", "nao_pronta")):
            with self.subTest(caso):
                self.assertEqual(out[caso], {"enviado": False, "motivo": motivo})
                self.assertEqual(out[f"{caso}_enviados"], 0, "recusa sem disparo")
        self.assertLess(out["ordem"].index("disparo"), out["ordem"].index("evento_da_pagina"))
        self.assertEqual(out["msg"]["existe"], True)
        self.assertEqual((out["msg"]["fromMe"], out["msg"]["remote"], out["msg"]["ack"]), (True, "90001@lid", 1))
        self.assertEqual(out["msg_ausente"], {"existe": False})


# ============================================================================ 3. reconciliacao
class ReconciliacaoTest(Base):
    TEXTO = "CORPO_SINTETICO relatorio das 14h"

    def test_registro_sem_envio_e_mensagem_igual_aceita_60s_antes_nao_confirma(self):
        """Achado C1: com 'enter' gravado sem disparo e mensagem identica aceita 60 s antes, a retomada confirmava a antiga."""
        aba = aba_padrao()
        aba.mensagem(LID, self.TEXTO, ack=1, t=int(dt.datetime.now().timestamp()) - 60)
        with envio.chave("relatorio:c1"):
            envio.marcar("relatorio:c1", "enter", hash_texto=envio.hash_texto(self.TEXTO))
            ok, info = self.enviar(aba, self.TEXTO)
        self.assertFalse(ok, info)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        self.assertEqual(aba.disparos(), 0)

    def test_tentativa_com_referencia_nao_confirma_por_texto_parecido(self):
        aba = aba_padrao()
        aba.mensagem(LID, self.TEXTO, ack=3, t=int(dt.datetime.now().timestamp()) - 60)
        with envio.chave("relatorio:c1b"):
            envio.marcar("relatorio:c1b", "tentativa", msg="G999999AB", alvo_h=_hash_id(LID), hash_texto=envio.hash_texto(self.TEXTO))
            ok, info = self.enviar(aba, self.TEXTO)
        self.assertFalse(ok, info)
        self.assertEqual(aba.disparos(), 0)

    def test_mesma_chave_com_conteudo_diferente_nao_herda_sucesso(self):
        """Achado C2: uma chave confirmada aceitava texto diferente como enviado."""
        aba = aba_padrao()
        with envio.chave("candidato:9"):
            self.assertTrue(self.enviar(aba, "CORPO_SINTETICO preco antigo")[0])
            ok, info = self.enviar(aba, "CORPO_SINTETICO preco novo")
        corpos = [m["body"] for m in self.saidas(aba, LID)]
        if ok:
            self.assertIn("CORPO_SINTETICO preco novo", corpos, "sucesso so com o conteudo novo no chat")
        self.assertEqual(corpos.count("CORPO_SINTETICO preco antigo"), 1)

    def test_aceite_tardio_na_segunda_consulta_sem_novo_disparo(self):
        """Achado C3: o registro incerto perdia o hash; com o aceite chegando depois, o resultado continuava incerto."""
        aba = aba_padrao()
        aba.acks = [0]
        with envio.chave("outbox:31"):
            r1 = self.enviar(aba, self.TEXTO)
            r2 = self.enviar(aba, self.TEXTO)               # reinicio: primeira consulta inconclusiva
            aba.chats[LID]["msgs"][-1]["acks"] = [2]        # o aceite chega depois
            r3 = self.enviar(aba, self.TEXTO)
        self.assertEqual([envio.codigo(r[1]) for r in (r1, r2)], [envio.INCERTO, envio.INCERTO])
        self.assertTrue(r3[0], r3)
        self.assertIn("reconciliado", r3[1])
        self.assertEqual(aba.disparos(), 1, "zero novo disparo")

    def test_incerto_guarda_referencia_minima_sem_dado_pessoal(self):
        aba = aba_padrao()
        aba.enter_envia = False
        with envio.chave("outbox:32"):
            self.enviar(aba, self.TEXTO)
            self.enviar(aba, self.TEXTO)
        st = envio.situacao("outbox:32")
        self.assertEqual(st["estado"], "incerto")
        self.assertTrue(st.get("msg") and st.get("alvo_h") and st.get("hash_texto"), st)
        self.assertEqual(st["hash_texto"], envio.hash_texto(self.TEXTO))
        pend = (Path(self._tmp.name) / "radar" / envio.ARQ_PENDENTES).read_text(encoding="utf-8")
        self.assert_privado(self.diario(), pend)
        self.assertNotIn("relatorio das 14h", self.diario() + pend)

    def test_reconciliacao_somente_leitura_confirma_o_que_saiu_e_mantem_o_resto_bloqueado(self):
        con = db.abrir()
        oid_ok = outbox.enfileirar(con, "CORPO_SINTETICO item que saiu", "rastreador-ares", "[incerto] x")
        oid_nao = outbox.enfileirar(con, "CORPO_SINTETICO item sem prova", "rastreador-ares", "[incerto] y")
        aba = aba_padrao()
        aba.mensagem(LID, "📬 reenvio CORPO_SINTETICO item que saiu", ack=2)
        suf = aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1]
        envio.marcar(f"outbox:{oid_ok}", "incerto", msg=suf, alvo_h=envio.hash_id(LID),
                     hash_texto=envio.hash_texto("📬 reenvio CORPO_SINTETICO item que saiu"))
        envio.marcar(f"outbox:{oid_nao}", "incerto", msg="G777777AB", alvo_h=envio.hash_id(LID),
                     hash_texto=envio.hash_texto("CORPO_SINTETICO item sem prova"))
        with mock.patch.object(rr, "sync_playwright", playwright_falso(PaginaFalsa(aba))):
            res = rr.reconciliar_incertos()
        estados = {r["chave"]: r["estado"] for r in res}
        self.assertEqual(estados, {f"outbox:{oid_ok}": "confirmado", f"outbox:{oid_nao}": "incerto"})
        self.assertEqual(outbox.aplicar_reconciliacao(con, res), [oid_ok])
        desf = dict(con.execute("SELECT id, desfecho FROM outbox").fetchall())
        self.assertEqual(desf, {oid_ok: "enviado", oid_nao: envio.DESFECHO_INCERTO})
        self.assertEqual(outbox.pendentes(con, 10), [], "nada volta a ficar pendente")
        self.assertEqual(aba.escritas(), 0, "a reconciliacao so le")
        self.posse_pegar.assert_called_once()
        self.posse_soltar.assert_called_once()
        with envio.chave(f"outbox:{oid_nao}"):
            ok, info = self.enviar(aba, "CORPO_SINTETICO item sem prova")
        self.assertEqual((ok, envio.codigo(info)), (False, envio.INCERTO), "sem prova continua bloqueado")
        self.assertEqual(aba.disparos(), 0)
        con.close()


# ============================================================================ 4. nao duplicar
class NaoDuplicarTest(Base):
    TEXTO = "CORPO_SINTETICO alerta"

    def _incerto(self, aba, ch):
        aba.enter_envia = False
        with envio.chave(ch):
            ok, info = self.enviar(aba, self.TEXTO)
        self.assertEqual(envio.codigo(info), envio.INCERTO)
        aba.enter_envia = True
        return aba.disparos()

    def _de_novo(self, aba, ch):
        with envio.chave(ch):
            return self.enviar(aba, self.TEXTO)

    def test_erro_ao_soltar_posse_depois_de_confirmar_e_drenagem_nao_duplicam(self):
        """Achado B1: excecao ao liberar a posse rebaixava a confirmacao a falha anterior; a fila reenviava."""
        aba = aba_padrao()
        self.posse_soltar.side_effect = RuntimeError("falha ao soltar (simulada)")
        estado = Path(self._tmp.name) / "estado.json"
        hist = Path(self._tmp.name) / "hist.jsonl"
        with mock.patch.object(rr, "sync_playwright", playwright_falso(PaginaFalsa(aba))), mock.patch("builtins.print"), \
                contextlib.redirect_stderr(io.StringIO()):
            codigo = ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                          montar_mensagem=lambda *a, **k: "CORPO_SINTETICO relatorio", estado_path=estado,
                                          hist_path=hist, enviar_zap=True, enviar_fn=rr.enviar_whatsapp, persistir=False,
                                          pausa_retentativa_s=-1)
            con = db.abrir()
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual(codigo, 0)
        self.assertEqual(len(self.saidas(aba, LID)), 1, "uma saida so")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0, "nada foi para a fila")
        con.close()

    def test_73_horas_depois_continua_bloqueado(self):
        aba = aba_padrao()
        n = self._incerto(aba, "alerta:73h")
        depois = dt.datetime.now() + dt.timedelta(hours=73)
        with mock.patch.object(envio, "_agora", return_value=depois):
            ok, info = self._de_novo(aba, "alerta:73h")
            self.assertFalse(ok)
            # so o diario (sem a lista de pendencias) tambem bloqueia depois de 73 h
            (Path(self._tmp.name) / "radar" / envio.ARQ_PENDENTES).unlink(missing_ok=True)
            ok2, _ = self._de_novo(aba, "alerta:73h")
        self.assertFalse(ok2)
        self.assertEqual(aba.disparos(), n, "nenhum disparo novo depois de 73 h")

    def test_compactacao_preserva_pendencia(self):
        aba = aba_padrao()
        n = self._incerto(aba, "alerta:compacta")
        arq = Path(self._tmp.name) / "radar" / envio.ARQ_DIARIO
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with arq.open("a", encoding="utf-8") as f:
            for i in range(7000):
                f.write(json.dumps({"ts": ts, "chave": f"outra:{i}", "estado": "confirmado", "hash_texto": "0" * 24}) + "\n")
        envio.marcar("outra:gatilho", "confirmado")        # passa do limite: compacta
        self.assertLess(arq.stat().st_size, 1_500_000)
        self.assertTrue(any(r["chave"] == "alerta:compacta" for r in envio._ler_registros()), "o diario compactado guarda a pendencia")
        (Path(self._tmp.name) / "radar" / envio.ARQ_PENDENTES).unlink(missing_ok=True)   # prova so pelo diario
        ok, info = self._de_novo(aba, "alerta:compacta")
        self.assertFalse(ok)
        self.assertEqual(aba.disparos(), n)

    def test_diario_truncado_nao_libera(self):
        aba = aba_padrao()
        n = self._incerto(aba, "alerta:trunca")
        (Path(self._tmp.name) / "radar" / envio.ARQ_DIARIO).write_text("", encoding="utf-8")
        ok, info = self._de_novo(aba, "alerta:trunca")
        self.assertFalse(ok)
        self.assertEqual(aba.disparos(), n)

    def test_linha_corrompida_no_meio_do_diario_bloqueia(self):
        aba = aba_padrao()
        n = self._incerto(aba, "alerta:corrompe")
        pasta = Path(self._tmp.name) / "radar"
        (pasta / envio.ARQ_PENDENTES).unlink(missing_ok=True)
        arq = pasta / envio.ARQ_DIARIO
        linhas = arq.read_text(encoding="utf-8").splitlines()
        linhas = ['{"ts": "2026-12-13 10:00:00", "chave": "alerta:corr' if "alerta:corrompe" in x else x for x in linhas]
        arq.write_text("\n".join(linhas + [json.dumps({"ts": "x", "chave": "outra", "estado": "confirmado"})]) + "\n", encoding="utf-8")
        ok, info = self._de_novo(aba, "alerta:corrompe")
        self.assertFalse(ok)
        self.assertEqual(aba.disparos(), n)

    def test_lista_de_pendencias_apagada_com_diario_intacto_bloqueia(self):
        aba = aba_padrao()
        n = self._incerto(aba, "alerta:lista")
        (Path(self._tmp.name) / "radar" / envio.ARQ_PENDENTES).unlink(missing_ok=True)
        ok, info = self._de_novo(aba, "alerta:lista")
        self.assertFalse(ok)
        self.assertEqual(aba.disparos(), n)

    def test_processo_morre_logo_depois_do_disparo(self):
        """A tentativa e gravada ANTES do disparo: se o processo morre logo depois, a proxima chamada nao dispara de novo."""
        aba = aba_padrao()
        enviar_original = aba._enviar

        def dispara_e_morre(a):
            enviar_original(a)
            raise KeyboardInterrupt("processo encerrado (simulado)")

        aba._enviar = dispara_e_morre
        with self.assertRaises(KeyboardInterrupt), envio.chave("alerta:morte"):
            self.enviar(aba, self.TEXTO)
        aba._enviar = enviar_original
        aba.chats[LID]["msgs"][-1]["acks"] = [0]
        ok, info = self._de_novo(aba, "alerta:morte")
        self.assertEqual((ok, envio.codigo(info)), (False, envio.INCERTO))
        self.assertEqual(aba.disparos(), 1)

    def test_excecao_na_saida_da_trava_depois_de_confirmar(self):
        @contextlib.contextmanager
        def trava_que_falha_ao_sair(*_a, **_k):
            yield None
            raise OSError("falha ao liberar a trava (simulada)")

        aba = aba_padrao()
        with mock.patch.object(rr.trava, "aguardar", side_effect=trava_que_falha_ao_sair), contextlib.redirect_stderr(io.StringIO()):
            ok, info = self.enviar(aba)
        self.assertTrue(ok, info)
        self.assertEqual(aba.disparos(), 1)

    def test_excecao_depois_de_gravar_a_tentativa_e_incerta_sem_repeticao(self):
        aba = aba_padrao()
        aba.falha_no_disparo = True
        ok, info = self.enviar(aba, tentativas=3)
        self.assertEqual((ok, envio.codigo(info)), (False, envio.INCERTO))
        self.assertEqual(aba.disparos(), 1)

    def test_excecao_no_canal_depois_de_confirmar_continua_confirmada(self):
        def canal(_t):
            envio.marcar("k:conf", "confirmado", hash_texto="h")
            raise RuntimeError("erro na limpeza (simulado)")

        ok, info = envio.chamar(canal, "x", "k:conf")
        self.assertTrue(ok, info)

    def test_resultado_incoerente_nao_confirma(self):
        casos = [((True, "[incerto] x"), False), ((True, "[tempo_esgotado] x"), False), ((False, "[confirmado] x"), False),
                 ((True, "[confirmado] x"), True), ((False, "[tempo_esgotado] x"), False), ((True, "ok"), True)]
        for ret, esperado in casos:
            with self.subTest(ret):
                ok, info = envio.chamar(lambda _t, r=ret: r, "x", "k:coerencia")
                self.assertIs(ok, esperado, info)
        self.assertTrue(envio.e_incerto(envio.chamar(lambda _t: (True, "[incerto] x"), "x", "k:c2")[1]))

    def test_teste_de_entrega_nao_homologa_resultado_incoerente(self):
        with mock.patch.object(ativacao.maquina, "pode_rodar", return_value=(True, "")):
            res = ativacao.teste_entrega(confirmo=True, enviar_fn=lambda _t: (True, "[incerto] canal incoerente"), agora=AGORA)
        self.assertFalse(res["confirmado_no_chat"])
        self.assertFalse(res["enviado"])
        self.assertFalse((Path(self._tmp.name) / "radar" / ativacao.ARQ_TESTE).exists(), "nao marca o teste do dia como feito")

    def test_consumidores_ponta_a_ponta_com_resultado_incoerente(self):
        canal = lambda _t: (True, "[incerto] canal incoerente")  # noqa: E731
        estado = Path(self._tmp.name) / "estado.json"
        hist = Path(self._tmp.name) / "hist.jsonl"
        with mock.patch("builtins.print"), contextlib.redirect_stderr(io.StringIO()):
            codigo = ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                          montar_mensagem=lambda *a, **k: "CORPO_SINTETICO relatorio", estado_path=estado,
                                          hist_path=hist, enviar_zap=True, enviar_fn=canal, persistir=False, pausa_retentativa_s=-1)
        self.assertEqual(codigo, 1)
        con = db.abrir()
        self.assertEqual([r[0] for r in con.execute("SELECT desfecho FROM outbox")], [envio.DESFECHO_INCERTO])
        oid = outbox.enfileirar(con, "CORPO_SINTETICO outro", "o", "[tempo_esgotado] x")
        with mock.patch("builtins.print"):
            outbox.drenar(con, canal)
        self.assertEqual(con.execute("SELECT desfecho FROM outbox WHERE id=?", (oid,)).fetchone()[0], envio.DESFECHO_INCERTO)
        con.close()


# ============================================================================ 5. independencia da coleta
class Relogio:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, float(s))


class ColetaIndependenteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.relogio = Relogio()
        self.eventos = []
        self.persistida_antes_do_envio = None
        cfg = Path(self._tmp.name) / "config.json"
        cfg.write_text(json.dumps({"chat_title": "+55 00 9000-0000"}), encoding="utf-8")
        for p in (mock.patch.dict(os.environ, {"CENTRAL_COMPRAS_DADOS_PRIVADOS": self._tmp.name}),
                  mock.patch.object(rr, "CONFIG_PATH", cfg),
                  mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)),
                  mock.patch.object(rr, "ZAP_VIVO_JS", Path(__file__)),
                  mock.patch("time.monotonic", self.relogio.monotonic),
                  mock.patch("time.sleep", self.relogio.sleep)):
            p.start()
            self.addCleanup(p.stop)

    def _coleta_persistida(self):
        con = db.abrir()
        try:
            return con.execute("SELECT ultimo_ok FROM fontes_saude WHERE fonte='falsa'").fetchone() is not None
        finally:
            con.close()

    def _transporte(self, cmd, **k):
        """zap-posse disputado por 295 s e zap-vivo que estoura o tempo dado (90 s no codigo da S02)."""
        if self.persistida_antes_do_envio is None:
            self.persistida_antes_do_envio = self._coleta_persistida()
        self.eventos.append(("envio", self.relogio.t))
        if cmd[0] == "node":
            self.relogio.t += float(k.get("timeout") or 0)
            raise subprocess.TimeoutExpired(cmd, k.get("timeout"))
        if "pegar" in cmd and self.relogio.t < 295:
            return subprocess.CompletedProcess(cmd, 2, stdout="RECUSADO: outra sessao", stderr="")
        return _posse_valida(cmd, **k)

    def _rodar(self, enviar_fn, coletor_extra_s=0.0):
        con = db.abrir()
        outbox.enfileirar(con, "CORPO_SINTETICO relatorio pendente", "rastreador-ares", "[tempo_esgotado] anterior",
                          agora_dt=AGORA - dt.timedelta(minutes=30))
        con.close()

        def coletor(_cfg):
            self.eventos.append(("coleta", self.relogio.t))
            self.relogio.t += coletor_extra_s
            return []

        impresso = []
        with mock.patch.object(rr.subprocess, "run", side_effect=self._transporte), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: impresso.append(" ".join(map(str, a)))):
            varredura.executar(enviar=True, enviar_fn=enviar_fn, coletores={"falsa": coletor}, fontes_cfg={"falsa": {}}, agora=AGORA)
        con = db.abrir()
        itens = [dict(r) for r in con.execute("SELECT id, tentativas, desfecho, enviado_em FROM outbox")]
        con.close()
        return impresso, itens

    def test_disputa_de_posse_e_zap_vivo_lento_nao_atrasam_a_coleta(self):
        """Achado D: pendencia + 295 s de disputa pela posse + 90 s de zap-vivo: o primeiro coletor so rodava aos 385 s, depois
        do limite de 360 s do passo `varrer`."""
        impresso, itens = self._rodar(rr.enviar_whatsapp)
        coletas = [t for e, t in self.eventos if e == "coleta"]
        self.assertEqual(len(coletas), 1)
        self.assertLess(coletas[0], 1.0, "a fonte e consultada antes de qualquer espera do WhatsApp")
        self.assertTrue(self.persistida_antes_do_envio, "o registro da coleta ja estava no banco quando o envio comecou")
        self.assertLessEqual(self.relogio.t, varredura._limite_passo_s(None), "o envio cabe no limite do passo")
        self.assertEqual(len(itens), 1)
        self.assertIsNone(itens[0]["desfecho"], "o item continua na fila")
        self.assertIsNone(itens[0]["enviado_em"])
        self.assertTrue(any(linha.startswith("[fila]") and "ok=False" in linha for linha in impresso), impresso)

    def test_caminho_normal_coleta_antes_de_enviar(self):
        ordem = []
        self.eventos = ordem

        def canal(_t):
            ordem.append(("envio", self.relogio.t))
            return True, "[confirmado] simulado"

        _, itens = self._rodar(canal)
        self.assertEqual([e for e, _ in ordem], ["coleta", "envio"])
        self.assertEqual(itens[0]["desfecho"], "enviado")

    def test_excecao_imediata_do_canal(self):
        def canal(_t):
            raise RuntimeError("canal quebrado (simulado)")

        impresso, itens = self._rodar(canal)
        self.assertEqual([e for e, _ in self.eventos], ["coleta"])
        self.assertTrue(self._coleta_persistida())
        self.assertIsNone(itens[0]["desfecho"])
        self.assertTrue(any("[fila]" in linha for linha in impresso))

    def test_sem_tempo_restante_o_envio_nem_comeca(self):
        impresso, itens = self._rodar(rr.enviar_whatsapp, coletor_extra_s=400.0)
        self.assertEqual([e for e, _ in self.eventos], ["coleta"], "sem prazo: nem posse nem zap-vivo")
        self.assertIsNone(itens[0]["desfecho"])
        self.assertTrue(any("prazo" in linha for linha in impresso), impresso)

    def test_limite_vem_da_configuracao_do_agendador(self):
        cfg = yaml.safe_load(Path(varredura.__file__).resolve().parents[1].joinpath("config", "radar_jobs.yaml").read_text(encoding="utf-8"))
        passos = [p for j in cfg["jobs"].values() for p in j.get("passos", []) if "varrer" in p.get("comando", [])]
        normal = min(float(p["timeout_min"]) * 60 for p in passos if "--so" not in p["comando"])
        so = min(float(p["timeout_min"]) * 60 for p in passos if "--so" in p["comando"])
        self.assertEqual(varredura._limite_passo_s(None), normal)
        self.assertEqual(varredura._limite_passo_s(["promobit"]), so)


class PrivacidadeR1Test(Base):
    def test_motivos_novos_sem_dado_pessoal(self):
        infos = []
        for prep in (lambda a: setattr(a, "falha_no_disparo", True), lambda a: setattr(a, "acks", [0]),
                     lambda a: a.chats.pop(LID), lambda a: setattr(a, "conta", "551193333444@c.us")):
            aba = aba_padrao()
            prep(aba)
            infos.append(self.enviar(aba, tentativas=1)[1])
        pend = Path(self._tmp.name) / "radar" / envio.ARQ_PENDENTES
        self.assert_privado(*infos, self.diario(), pend.read_text(encoding="utf-8") if pend.exists() else "")
        for m in MARCADORES_PROIBIDOS:
            self.assertNotIn(m, "".join(infos))


if __name__ == "__main__":
    unittest.main()
