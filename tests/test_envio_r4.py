"""S02-R4: reproducao do parecer do Codex sobre a S02-R3 (9e9928e), achados A1 a A9, armadilhas para as 5 mutacoes que
sobreviveram (M_IND_05, 06, 07, 13 e 14) e as decisoes do Josemar de 15/12/2026 (ler o chat antes de disparar; descartar a
copia de item antigo repetido).

Tudo simulado: pagina, transporte, posse, relogio, home e banco em pasta temporaria. Telefone, ids e textos sao ficticios.
Sem WhatsApp, CDP ou auxiliar real. As falhas sao INJETADAS; nenhuma foi vista na operacao.
"""

import contextlib
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from radar import caminhos, db, envio, outbox
from scripts import rastrear_robos_bf as rr
from tests.test_envio_r2 import _enfileirar, _marcar_incerto
from tests.test_envio_r3 import AGORA, LID_NOVO, R3, RAIZ, MigracaoR3Test
from tests.test_envio_seguro import CONTA, LID, AbaFalsa, PaginaFalsa, aba_padrao, playwright_falso

OUTRA_CONTA_DIG = "551193333444"


class R4(R3):
    def limpar_diario(self):
        for arq in self.pasta().glob("envios*"):
            shutil.rmtree(arq) if arq.is_dir() else arq.unlink()

    def candidato(self, con, cid, oferta_id, mensagem):
        con.execute("INSERT INTO candidatos_alerta (id, oferta_id, produto, familia, classe, score, mensagem, criado_em, expira_em) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", (cid, oferta_id, "p", "f", "ALTA", 1.0, mensagem, "2026-12-13 09:00:00", "2099-01-01 00:00:00"))
        con.commit()

    def pend_divergente(self, chave, msg):
        arq = self.pasta() / envio.ARQ_PENDENTES
        dados = json.loads(arq.read_text(encoding="utf-8")) if arq.exists() else {}
        dados.setdefault(chave, {"estado": "incerto"})["msg"] = msg
        arq.write_text(json.dumps(dados), encoding="utf-8")


# ============================================================================ A3: uma identidade por alerta
class AlertaUmaIdentidadeTest(R4):
    TEXTO = "CORPO_SINTETICO alerta legado"

    def test_alerta_antigo_drenado_e_depois_entregue_pelo_candidato_dispara_uma_vez(self):
        """Parecer A3: linha v4 (sem entrega) + candidato pendente da mesma oferta e texto; drenar e depois _entregar."""
        for ack in (1, 0):
            with self.subTest(ack=ack):
                self.limpar_diario()
                con = self.banco()
                con.execute("DELETE FROM outbox")
                con.execute("DELETE FROM candidatos_alerta")
                texto = f"{self.TEXTO} {ack}"
                self.legado(con, texto, tipo="alerta", origem="radar-alerta", oferta_id=7)
                self.candidato(con, 10, 7, texto)
                aba = aba_padrao()
                aba.acks = [ack]
                with self.canal(aba):
                    outbox.drenar(con, rr.enviar_whatsapp, revalidar=lambda _o: (True, "ativa"), agora_dt=AGORA)
                    self.entregar_alerta(con, texto, oferta_id=7, cid=10)
                self.assertEqual(aba.disparos(), 1, "o mesmo alerta nao sai pela fila e de novo pelo candidato")

    def test_item_adotado_como_alerta_e_visto_pela_rota_do_candidato(self):
        """A chave `alerta:<oferta>:<hash>` (varredura) e `candidato:<id>` (prioridade) sao a mesma entrega."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        chave_v = f"alerta:7:{envio.hash_texto(self.TEXTO)}"
        aba = aba_padrao()
        aba.acks = [0]                                   # disparo sem aceite: fica incerto na fila com a chave da varredura
        with self.canal(aba):
            ok, info = envio.chamar(rr.enviar_whatsapp, self.TEXTO, chave_v)
            self.assertTrue(envio.e_incerto(info), info)
            outbox.enfileirar(con, self.TEXTO, "radar-alerta", info, tipo="alerta", oferta_id=7, entrega=chave_v, agora_dt=AGORA)
            self.entregar_alerta(con, self.TEXTO, oferta_id=7, cid=10)
        self.assertEqual(aba.disparos(), 1)
        self.assertTrue(envio.pendente("candidato:10"), "a prova sem desfecho passou para a chave do candidato")

    def test_varredura_confirmada_e_candidato_igual_depois(self):
        """Sem item na fila (a varredura confirmou), o candidato com o mesmo texto le o chat e nao repete."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        aba = aba_padrao()
        with self.canal(aba):
            self.assertTrue(envio.chamar(rr.enviar_whatsapp, self.TEXTO, f"alerta:7:{envio.hash_texto(self.TEXTO)}")[0])
            self.entregar_alerta(con, self.TEXTO, oferta_id=7, cid=10)
        self.assertEqual(aba.disparos(), 1)


    def test_candidato_incerto_sem_mensagem_no_chat_bloqueia_a_rota_da_varredura(self):
        """Sentido inverso, sem ajuda da leitura do chat: o candidato disparou sem desfecho e a mensagem nao aparece. A varredura
        com a chave `alerta:` precisa herdar a incerteza e nao disparar."""
        con = self.banco()
        self.candidato(con, 10, 7, self.TEXTO)
        _enfileirar(con, self.TEXTO, "[incerto] x", entrega="candidato:10", tipo="alerta", oferta_id=7, agora_dt=AGORA)
        _marcar_incerto("candidato:10", "G1010101", self.TEXTO, conta_h=envio.hash_id("550090000000"))
        chave_v = f"alerta:7:{envio.hash_texto(self.TEXTO)}"
        aba = aba_padrao()
        with self.canal(aba):
            bloqueio = outbox.adotar_legado(con, texto=self.TEXTO, origem="radar-alerta", tipo="alerta", entrega=chave_v, oferta_id=7)
            ok, info = bloqueio if bloqueio else envio.chamar(rr.enviar_whatsapp, self.TEXTO, chave_v)
        self.assertFalse(ok)
        self.assertEqual(aba.disparos(), 0, info)


# ============================================================================ A1: conta lida sem importar o canal
SCRIPT_A1 = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from radar import db, envio, outbox
con = db.abrir()
saida = {"canal_importado": "scripts.rastrear_robos_bf" in sys.modules, "conta": envio.conta_esperada_h() is not None,
         "vencidas": outbox.encerrar_vencidas(con), "marcados": outbox.aplicar_reconciliacao(con)}
saida["desfechos"] = [r[0] for r in con.execute("SELECT desfecho FROM outbox ORDER BY id")]
saida["canal_importado_depois"] = "scripts.rastrear_robos_bf" in sys.modules
print(json.dumps(saida))
"""


class ContaSemCanalTest(R4):
    def test_rotas_offline_sem_o_canal_importado_nao_rebaixam_entrega_confirmada(self):
        aba = aba_padrao()
        con = self.banco()
        with self.canal(aba):
            with envio.chave("relatorio:semcanal:1"):
                self.assertTrue(self.enviar(aba, "CORPO_SINTETICO sem canal 1")[0])
            with envio.chave("relatorio:semcanal:2"):
                self.assertTrue(self.enviar(aba, "CORPO_SINTETICO sem canal 2")[0])
        _enfileirar(con, "CORPO_SINTETICO sem canal 1", "[incerto] x", entrega="relatorio:semcanal:1")
        _enfileirar(con, "CORPO_SINTETICO sem canal 2", "[tempo_esgotado] x", entrega="relatorio:semcanal:2",
                    agora_dt=dt.datetime.now() - dt.timedelta(days=3))
        con.close()
        home = Path(self._tmp.name) / "home"
        cfg = home / ".central-compras" / "dados-privados" / "rastreador-robos" / "config.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"conta_esperada": CONTA}), encoding="utf-8")
        arq = Path(self._tmp.name) / "a1.py"
        arq.write_text(SCRIPT_A1, encoding="utf-8")
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "CENTRAL_COMPRAS_DADOS_PRIVADOS": self._tmp.name}
        r = subprocess.run([sys.executable, str(arq), str(RAIZ)], capture_output=True, text=True, timeout=60, env=env)
        saida = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertFalse(saida["canal_importado_depois"], "a rota offline nao precisa do canal")
        self.assertTrue(saida["conta"], "a conta esperada vem da config privada")
        self.assertEqual(saida["desfechos"], ["enviado", "enviado"], saida)


# ============================================================================ A2: troca so do lid
class LidTrocadoOfflineTest(R4):
    TEXTO = "CORPO_SINTETICO lid trocado"
    CHAVE = "relatorio:lid:1"

    def _bloquear_pelo_lid(self, con):
        aba = aba_padrao()
        with envio.chave(self.CHAVE):
            self.assertTrue(self.enviar(aba, self.TEXTO)[0])
        oid = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=self.CHAVE)
        nova = AbaFalsa().chat(LID_NOVO, "Voce", t=1)
        nova.lid = LID_NOVO
        with self.canal(nova):
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertEqual(self.desfechos(con), [envio.DESFECHO_INCERTO])
        return aba, nova, oid

    def test_reconciliacao_offline_nao_desfaz_o_bloqueio(self):
        con = self.banco()
        self._bloquear_pelo_lid(con)
        self.assertEqual(outbox.aplicar_reconciliacao(con, []), [])
        self.assertEqual(self.desfechos(con), [envio.DESFECHO_INCERTO])

    def test_recuperacao_com_aba_ocupada_nao_desfaz_o_bloqueio(self):
        con = self.banco()
        _aba, nova, oid = self._bloquear_pelo_lid(con)
        con.execute("UPDATE outbox SET desfecho=NULL WHERE id=?", (oid,))    # o item volta a fila (ex.: reparo manual)
        con.commit()
        self.posse_pegar.return_value = (False, "ocupada")
        with self.canal(nova):
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertNotIn("enviado", self.desfechos(con))
        self.assertEqual(nova.disparos(), 0)

    def test_lid_de_volta_recupera_pela_leitura_ao_vivo(self):
        con = self.banco()
        aba, nova, _oid = self._bloquear_pelo_lid(con)
        with self.canal(aba):
            rr.reconciliar_incertos()
        outbox.aplicar_reconciliacao(con, [])
        self.assertEqual((self.desfechos(con), aba.disparos() + nova.disparos()), (["enviado"], 1))


# ============================================================================ A4: alerta vencido e o diario
class AlertaVencidoComDiarioTest(R4):
    TEXTO = "CORPO_SINTETICO alerta vencido"

    def _vencido(self, con, chave):
        return _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega=chave, tipo="alerta", oferta_id=5, ttl_min=1,
                           agora_dt=AGORA - dt.timedelta(hours=1))

    def test_confirmado_no_diario_nao_e_descartado_na_revalidacao(self):
        con = self.banco()
        self._vencido(con, "candidato:50")
        aba = aba_padrao()
        with self.canal(aba):
            with envio.chave("candidato:50"):
                self.assertTrue(self.enviar(aba, self.TEXTO)[0])   # confirmou; a queda veio antes do UPDATE da fila
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=lambda _o: (False, "oferta encerrada"), agora_dt=AGORA)
        self.assertEqual((self.desfechos(con), aba.disparos()), (["enviado"], 1))

    def test_diario_ilegivel_conserva_o_alerta(self):
        con = self.banco()
        self._vencido(con, "candidato:51")
        self.pasta().mkdir(parents=True, exist_ok=True)
        (self.pasta() / envio.ARQ_DIARIO).write_text('{"chave": "x", "estado": "confirmado"}\nLIXO_CORROMPIDO\n'
                                                      '{"chave": "y", "estado": "confirmado"}\n', encoding="utf-8")
        aba = aba_padrao()
        with self.canal(aba):
            outbox.drenar(con, rr.enviar_whatsapp, revalidar=lambda _o: (False, "oferta encerrada"), agora_dt=AGORA)
        self.assertEqual((self.desfechos(con), aba.disparos()), ([None], 0))

    def test_confirmacao_que_chega_depois_do_descarte_prevalece(self):
        con1 = self.banco()
        con2 = self.banco()
        oid = _enfileirar(con1, self.TEXTO, "[tempo_esgotado] x", entrega="candidato:52", tipo="alerta", oferta_id=5, agora_dt=AGORA)
        aba = aba_padrao()

        def lento(t):
            ret = rr.enviar_whatsapp(t)
            con2.execute("UPDATE outbox SET desfecho='descartado_revalidacao' WHERE id=?", (oid,))   # a outra conexao descartou
            con2.commit()
            return ret

        with self.canal(aba):
            outbox.drenar(con1, lento, agora_dt=AGORA)
        linha = self.linhas(con1)[0]
        self.assertEqual((linha["desfecho"], linha["enviado_em"] is not None, aba.disparos()), ("enviado", True, 1))


# ============================================================================ A5: as tres testemunhas juntas
class TresTestemunhasTest(R4):
    TEXTO = "CORPO_SINTETICO testemunhas"

    def test_mensagem_reivindicada_so_na_testemunha_sqlite(self):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[incerto] x", entrega="candidato:101")
        _enfileirar(con, self.TEXTO, "[incerto] y", entrega="candidato:102")
        aba = aba_padrao()
        with self.canal(aba), envio.chave("candidato:101"):
            self.assertTrue(self.enviar(aba, self.TEXTO)[0])
        suf = aba.chats[LID]["msgs"][-1]["id"].rsplit("_", 1)[1]
        _marcar_incerto("candidato:102", suf, self.TEXTO)
        (self.pasta() / envio.ARQ_DIARIO).unlink()
        with self.canal(aba):
            rr.reconciliar_incertos()
        outbox.aplicar_reconciliacao(con, [])
        self.assertEqual(self.desfechos(con), ["enviado", envio.DESFECHO_INCERTO], "uma mensagem prova uma entrega so")

    def test_confirmacao_so_na_testemunha_sqlite_vale_na_chamada(self):
        aba = aba_padrao()

        def perde_o_diario(t):
            rr.enviar_whatsapp(t)
            (self.pasta() / envio.ARQ_DIARIO).unlink()
            raise RuntimeError("erro na limpeza depois de confirmar")

        with self.canal(aba):
            ok, info = envio.chamar(perde_o_diario, self.TEXTO, "relatorio:limpeza:1")
        self.assertTrue(ok, info)
        self.assertEqual(aba.disparos(), 1)

    def test_heranca_de_chave_em_conflito_continua_bloqueada(self):
        _marcar_incerto("outbox:7", "G1111111", self.TEXTO)
        self.pend_divergente("outbox:7", "G2222222")
        self.assertTrue(envio.situacao("outbox:7").get("conflito"))
        envio.herdar("candidato:7", "outbox:7", envio.hash_texto(self.TEXTO))
        nova = envio.situacao("candidato:7")
        self.assertTrue(nova.get("conflito"), nova)
        self.assertFalse(envio.marcar_se_pendente("candidato:7", nova, "confirmado"))

    def test_compactacao_nao_apaga_pendencia_da_testemunha_sqlite(self):
        antigo = dt.datetime.now() - dt.timedelta(days=40)
        with mock.patch.object(envio, "_agora", lambda: antigo):
            envio.marcar("candidato:8", "confirmado", msg="G8888888", alvo_h=envio.hash_id(LID), hash_texto=envio.hash_texto(self.TEXTO))
        self.pend_divergente("candidato:8", "G8888889")       # pendente so na lista
        envio._compactar()
        con = sqlite3.connect(str(self.pasta() / envio.ARQ_SOMBRA))
        try:
            n = con.execute("SELECT COUNT(*) FROM registros WHERE chave='candidato:8'").fetchone()[0]
        finally:
            con.close()
        self.assertGreaterEqual(n, 1)


# ============================================================================ A6: prazo dentro das esperas
class PrazoNaEsperaTest(R4):
    def setUp(self):
        super().setUp()
        self.t = 1000.0
        for p in (mock.patch("time.monotonic", lambda: self.t),
                  mock.patch("time.sleep", lambda s: setattr(self, "t", self.t + max(0.0, float(s))))):
            p.start()
            self.addCleanup(p.stop)

    def _cinco_rodadas(self, con, aba):
        hist = []
        with self.canal(aba):
            for _ in range(5):
                with envio.prazo(30):
                    outbox.drenar(con, rr.enviar_whatsapp)
                linha = self.linhas(con)[0]
                hist.append((linha["tentativas"], linha["desfecho"]))
        return hist

    def test_prazo_estourado_na_posse(self):
        con = self.banco()
        _enfileirar(con, "CORPO_SINTETICO posse lenta", "[tempo_esgotado] x", entrega="relatorio:posse:1")

        def demora(*_a, **_k):
            self.t += 50
            return False, "aba com outra sessao (espera esgotada)"

        self.posse_pegar.side_effect = demora
        aba = aba_padrao()
        self.assertEqual(self._cinco_rodadas(con, aba), [(1, None)] * 5)
        self.assertEqual(aba.disparos(), 0)

    def test_prazo_estourado_na_trava(self):
        con = self.banco()
        _enfileirar(con, "CORPO_SINTETICO trava lenta", "[tempo_esgotado] x", entrega="relatorio:trava:1")

        def trava_lenta(*_a, **_k):
            self.t += 50
            raise rr.trava.TravaOcupada("ocupada")

        aba = aba_padrao()
        with mock.patch.object(rr.trava, "aguardar", trava_lenta):
            self.assertEqual(self._cinco_rodadas(con, aba), [(1, None)] * 5)

    def test_prazo_estourado_preparando_a_wajs(self):
        con = self.banco()
        _enfileirar(con, "CORPO_SINTETICO preparar lento", "[tempo_esgotado] x", entrega="relatorio:prep:1")
        teste = self

        def preparar_lento(_self, espera_s=20.0):
            teste.t += 50
            return False

        aba = aba_padrao()
        with mock.patch.object(rr.PortaPlaywright, "preparar", preparar_lento):
            self.assertEqual(self._cinco_rodadas(con, aba), [(1, None)] * 5)


    def test_canal_devolve_tempo_quando_a_espera_consome_o_prazo(self):
        """Camada 1: o proprio canal diz `[tempo_esgotado]` (nao posse, trava ou sessao) quando a espera acabou com o prazo."""
        teste = self

        def posse_lenta(*_a, **_k):
            teste.t += 50
            return False, "espera esgotada"

        def trava_lenta(*_a, **_k):
            teste.t += 50
            raise rr.trava.TravaOcupada("ocupada")

        def preparar_lento(_self, espera_s=20.0):
            teste.t += 50
            return False

        casos = (("posse", mock.patch.object(rr, "_adquirir_posse_zap", posse_lenta)),
                 ("trava", mock.patch.object(rr.trava, "aguardar", trava_lenta)),
                 ("preparar", mock.patch.object(rr.PortaPlaywright, "preparar", preparar_lento)))
        for nome, patch in casos:
            with self.subTest(nome), patch, envio.prazo(30):
                ok, info = self.enviar(aba_padrao(), f"CORPO_SINTETICO {nome}", tentativas=1)
                self.assertEqual(envio.codigo(info), envio.TEMPO, info)

    def test_fila_nao_conta_espera_sem_saldo_como_tentativa(self):
        """Camada 2: mesmo que o canal diga posse, trava ou sessao, sem saldo a fila nao gasta tentativa."""
        with envio.prazo(30):
            self.t += 50
            for cod in (envio.POSSE, envio.SESSAO, envio.TEMPO):
                with self.subTest(cod):
                    self.assertTrue(envio.sem_saldo(f"[{cod}] x"))
            self.assertFalse(envio.sem_saldo(f"[{envio.DESTINO_AUSENTE}] x"))
        with envio.prazo(300):
            self.assertFalse(envio.sem_saldo(f"[{envio.POSSE}] x"), "com saldo, posse ocupada e tentativa normal")


# ============================================================================ A7: enfileirar condicionado
class EnfileirarCondicionadoTest(R4):
    def test_enfileirar_nao_sobrescreve_confirmacao_intercalada(self):
        con2 = self.banco()
        texto = "CORPO_SINTETICO enfileirar"
        oid = _enfileirar(con2, texto, "[tempo_esgotado] x", entrega="relatorio:cas:1")

        class Intercala(sqlite3.Connection):
            def execute(self_, sql, *a):
                if sql.startswith("UPDATE outbox SET desfecho = ?, ultimo_erro = ? WHERE id = ?"):
                    con2.execute("UPDATE outbox SET desfecho='enviado', enviado_em='2026-12-13 10:01:00' WHERE id=?", (oid,))
                    con2.commit()
                return super().execute(sql, *a)

        con1 = sqlite3.connect(str(caminhos.db_path()), factory=Intercala, timeout=30)
        con1.row_factory = sqlite3.Row
        self.addCleanup(con1.close)
        outbox.enfileirar(con1, texto, "rastreador-ares", "[incerto] retorno atrasado", entrega="relatorio:cas:1")
        linha = self.linhas(con2)[0]
        self.assertEqual((linha["desfecho"], linha["enviado_em"]), ("enviado", "2026-12-13 10:01:00"))


# ============================================================================ A8: ponte, lado Python
class PonteLadoPythonTest(R4):
    def test_recusa_de_origem_e_falha_antes_do_disparo(self):
        aba = aba_padrao()
        aba._enviar = lambda _a: {"enviado": False, "motivo": "origem"}
        texto = "CORPO_SINTETICO origem recusada"
        ok, info = self.enviar(aba, texto, tentativas=1)
        self.assertFalse(ok)
        self.assertEqual(envio.codigo(info), envio.SESSAO, info)
        self.assertFalse(envio.pendente(envio.chave_atual(texto)), "recusa exata nao deixa incerteza")

    def test_preparar_nao_roda_nada_fora_do_whatsapp(self):
        class Pg:
            url = "https://exemplo.invalid/"
            chamadas: list = []

            def evaluate(self, *a):
                self.chamadas.append(a)
                return False

        pg = Pg()
        with mock.patch.object(rr, "WAJS_PATH", Path(self._tmp.name) / "sem-wajs.js"):
            self.assertFalse(rr.PortaPlaywright(pg).preparar(espera_s=0))
        self.assertEqual(pg.chamadas, [])


# ============================================================================ A8 e M_IND_07: ponte, JS real com WPP falso
@unittest.skipUnless(shutil.which("node"), "node nao instalado: a ponte JS nao pode ser exercitada")
class PonteJsR4Test(unittest.TestCase):
    HARNESS = r"""
const porta = %s;
const LID = '90001@lid', CONTA = '550090000000@c.us', ID = 'true_' + LID + '_3EB0ABCDEF12';
const dorme = ms => new Promise(r => setTimeout(r, ms));
function wpp(o) {
  o = Object.assign({}, o || {});
  const W = {
    isReady: o.isReady === undefined ? true : o.isReady, enviados: [],
    conn: {isMainReady: o.isMainReady || (() => true), isAuthenticated: () => true,
           getMyUserId: () => ({_serialized: CONTA}), getMyUserLid: () => ({_serialized: LID})},
    whatsapp: {ChatStore: {get: id => ({id: {_serialized: id}, msgs: {getModelsArray: () => o.locais || []}}), getModelsArray: () => []},
               MsgStore: {get: id => undefined},
               MsgKey: {fromString: s => ({toString: () => s, fromMe: true, remote: {toString: () => s.split('_')[1]}})}},
    chat: {generateMessageID: async id => ({toString: () => ID}),
           getMessageById: async id => { if (o.ler === 'demora') { await dorme(100); return null; }
                                         if (o.ler === 'outro') throw new Error('falha qualquer');
                                         throw Object.assign(new Error('nao achou'), {code: 'msg_not_found'}); },
           getMessages: o.semGetMessages ? undefined : async (id, opt) => ('ret' in o ? o.ret : (o.lista || [])),
           sendTextMessage: async (id, texto, opt) => { W.enviados.push({id, texto, opt}); return {id: opt.messageId}; }},
  };
  return W;
}
const mk = (id, fromMe, t, body, remote) => ({id: {_serialized: id, fromMe: fromMe, remote: {_serialized: remote || LID}}, t: t, ack: 2,
                                             type: 'chat', body: body});
(async () => {
  const out = {};
  const run = async (nome, o, a) => {
    const W = wpp(o);
    global.window = {WPP: W, location: {origin: 'https://web.whatsapp.com'}};
    try { out[nome] = await porta(a); } catch (e) { out[nome] = {excecao: true}; }
    out[nome + '_n'] = W.enviados.length; out[nome + '_opt'] = W.enviados.length ? W.enviados[0].opt : null;
  };
  const env = {op: 'enviar', id: LID, texto: 'CORPO', msg_id: ID, conta: '550090000000', limite_ms: 200};
  const ler = {op: 'msg', id: ID, conta: '550090000000', limite_ms: 50};
  await run('ok', {}, env);
  await run('ler_nao_existe', {}, ler);
  await run('ler_demora', {ler: 'demora'}, ler);
  await run('ler_outro_erro', {ler: 'outro'}, ler);
  await run('pronto_texto', {isReady: 'false'}, {op: 'estado'});
  await run('main_texto', {isMainReady: () => 'false'}, {op: 'estado'});
  await run('env_pronto_texto', {isReady: 'true'}, env);
  for (const [nome, v] of [['zero', 0], ['passado', Date.now() - 1000], ['texto', '9999999999999'], ['nan', NaN]])
    await run('ate_' + nome, {}, Object.assign({}, env, {ate_ms: v}));
  await run('ate_futuro', {}, Object.assign({}, env, {ate_ms: Date.now() + 60000}));
  const agora = Math.floor(Date.now() / 1000);
  const lista = [mk('true_' + LID + '_AAAAAA1', true, agora, 'CORPO A'), mk('false_' + LID + '_BBBBBB2', false, agora, 'de outro'),
                 mk('true_' + LID + '_CCCCCC3', true, agora - 999999, 'velha'),
                 mk('true_551191111222@c.us_DDDDDD4', true, agora, 'outro chat', '551191111222@c.us')];
  const rec = {op: 'recentes', id: LID, desde: agora - 3600, n: 50, conta: '550090000000', limite_ms: 200};
  await run('recentes', {lista: lista, locais: [mk('true_' + LID + '_EEEEEE5', true, agora, 'local'), lista[0]]}, rec);
  await run('recentes_sem_getmessages', {semGetMessages: true, locais: [mk('true_' + LID + '_EEEEEE5', true, agora, 'local')]}, rec);
  await run('recentes_null', {ret: null}, rec);
  await run('recentes_objeto', {ret: {erro: 'falha_api'}}, rec);
  await run('recentes_t_nan', {lista: [mk('true_' + LID + '_FFFFFF6', true, NaN, 'CORPO A'), mk('true_' + LID + '_GGGGGG7', true, agora, 'CORPO B')]}, rec);
  await run('recentes_fora', {}, Object.assign({}, rec, {id: '551191111222@c.us'}));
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

    def recusa(self, nome, motivo=None):
        self.assertIs(self.out[nome].get("enviado"), False, (nome, self.out[nome]))
        if motivo:
            self.assertEqual(self.out[nome].get("motivo"), motivo, nome)
        self.assertEqual(self.out[nome + "_n"], 0, nome)

    def test_opcoes_do_disparo_sem_efeito_acessorio(self):
        """M_IND_07: detectMentioned, waitForAck, markIsRead e linkPreview desligados (o padrao da wa-js os liga)."""
        self.assertIs(self.out["ok"]["enviado"], True)
        opt = self.out["ok_opt"]
        for k in ("detectMentioned", "waitForAck", "markIsRead", "linkPreview"):
            with self.subTest(k):
                self.assertIs(opt[k], False)

    def test_leitura_so_trata_msg_not_found_como_ausencia(self):
        self.assertEqual(self.out["ler_nao_existe"], {"existe": False})
        self.assertEqual(self.out["ler_demora"], {"excecao": True}, "tempo esgotado sobe, nao vira 'nao existe'")
        self.assertEqual(self.out["ler_outro_erro"], {"excecao": True})

    def test_prontidao_estritamente_booleana(self):
        self.assertIs(self.out["pronto_texto"]["pronto"], False)
        self.assertIs(self.out["main_texto"]["pronto"], False)
        self.recusa("env_pronto_texto", "nao_pronta")

    def test_prazo_zero_vencido_ou_invalido_nao_dispara(self):
        for nome in ("zero", "passado", "texto", "nan"):
            with self.subTest(nome):
                self.recusa("ate_" + nome, "prazo")
        self.assertIs(self.out["ate_futuro"]["enviado"], True)

    def test_leitura_previa_so_devolve_mensagens_desta_conta_no_chat_e_na_janela(self):
        self.assertEqual(sorted(m["id"].rsplit("_", 1)[1] for m in self.out["recentes"]), ["AAAAAA1", "EEEEEE5"])

    def test_leitura_previa_que_falha_nunca_vira_chat_vazio(self):
        """S02-R5 (B3): sem `getMessages`, ou com resposta que nao e lista, a ponte LEVANTA (o canal nao dispara); `t` invalido
        (NaN) nao entra na leitura."""
        for nome in ("recentes_sem_getmessages", "recentes_null", "recentes_objeto"):
            with self.subTest(nome):
                self.assertEqual(self.out[nome], {"excecao": True})
        self.assertEqual([m["id"].rsplit("_", 1)[1] for m in self.out["recentes_t_nan"]], ["GGGGGG7"])
        self.assertIsNone(self.out["recentes_fora"])
        self.assertEqual(self.out["recentes_n"], 0)


# ============================================================================ A9: reparo do esquema e backup
class EsquemaEBackupTest(R4):
    def test_reparo_do_esquema_restaura_as_identidades_salvas(self):
        caminho = MigracaoR3Test._v4(self)
        con = db.abrir(caminho)
        con.execute("INSERT INTO outbox (criado_em, origem, texto, entrega) VALUES ('2026-12-13 09:00:00','o','CORPO novo','candidato:55')")
        con.commit()
        db.reverter(con, 4)
        con.execute("INSERT INTO schema_migracoes (versao, descricao, aplicada_em) VALUES (5, 'registro sem a coluna', '2026-12-14')")
        con.commit()
        con.close()
        con = db.abrir(caminho)
        try:
            self.assertEqual([r[0] for r in con.execute("SELECT entrega FROM outbox ORDER BY id")], [None, "candidato:55"])
        finally:
            con.close()

    def test_backup_que_falha_nao_deixa_arquivo(self):
        caminho = MigracaoR3Test._v4(self)
        antes = set(caminhos.backups_dir().glob("*"))
        with mock.patch.object(db, "_conectar", side_effect=sqlite3.OperationalError("falha simulada")), \
                self.assertRaises(sqlite3.OperationalError):
            db.backup(caminho, motivo="falha")
        self.assertEqual(set(caminhos.backups_dir().glob("*")), antes)


# ============================================================================ armadilhas das mutacoes sobreviventes
class ArmadilhasMutacaoTest(R4):
    TEXTO = "CORPO_SINTETICO armadilha"

    def test_m05_encerrar_vencido_exige_prova_compativel(self):
        con = self.banco()
        _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:m05:1", agora_dt=dt.datetime.now() - dt.timedelta(days=3))
        h = envio.hash_texto(self.TEXTO)
        envio.marcar("relatorio:m05:1", "confirmado", msg="G5555555", alvo_h=envio.hash_id(LID), hash_texto=h, ent_h=h,
                     conta_h=envio.hash_id(OUTRA_CONTA_DIG))
        outbox.encerrar_vencidas(con)
        self.assertEqual(self.desfechos(con), [envio.DESFECHO_INCERTO], "confirmacao de outra conta nao vira enviado")

    def test_m06_falha_atrasada_nao_mexe_em_item_ja_confirmado(self):
        con = self.banco()
        con2 = self.banco()
        oid = _enfileirar(con, self.TEXTO, "[tempo_esgotado] x", entrega="relatorio:m06:1")

        def canal(_t):
            con2.execute("UPDATE outbox SET desfecho='enviado', enviado_em='2026-12-13 10:05:00', ultimo_erro=NULL WHERE id=?", (oid,))
            con2.commit()
            return envio.resultado(envio.DESTINO_AUSENTE, "chat sumiu")

        outbox.drenar(con, canal)
        linha = self.linhas(con)[0]
        self.assertEqual((linha["desfecho"], linha["tentativas"], linha["ultimo_erro"]), ("enviado", 1, None))

    def test_m13_marcar_se_pendente_recusa_conflito(self):
        _marcar_incerto("candidato:13", "G1313131", self.TEXTO)
        self.pend_divergente("candidato:13", "G1313132")
        lida = envio.situacao("candidato:13")
        self.assertTrue(lida.get("conflito"))
        antes = len(envio._ler_registros())
        self.assertFalse(envio.marcar_se_pendente("candidato:13", lida, "confirmado"))
        self.assertEqual(len(envio._ler_registros()), antes)

    def test_m14_copias_de_item_antigo_com_uma_prova(self):
        """Decisao do Josemar: quem tem a prova segue; a copia e descartada; nada e disparado de novo."""
        for onde in ("mais_antigo", "mais_novo"):
            with self.subTest(onde):
                self.limpar_diario()
                con = self.banco()
                con.execute("DELETE FROM outbox")
                texto = f"{self.TEXTO} {onde}"
                enviado = dict(desfecho="enviado", enviado="2026-12-13 09:10:00")
                a = self.legado(con, texto, **(enviado if onde == "mais_antigo" else {}))
                b = self.legado(con, texto, **(enviado if onde == "mais_novo" else {}))
                aba = aba_padrao()
                with self.canal(aba):
                    self.ciclo(texto)
                    outbox.drenar(con, rr.enviar_whatsapp)
                self.assertEqual(aba.disparos(), 0)
                d = {r["id"]: r["desfecho"] for r in self.linhas(con)}
                dono, copia = (a, b) if onde == "mais_antigo" else (b, a)
                self.assertEqual((d[dono], d[copia]), ("enviado", envio.DESFECHO_DUPLICATA))

    def test_m14_duas_provas_proprias_ficam_bloqueadas(self):
        con = self.banco()
        texto = f"{self.TEXTO} duas provas"
        a = self.legado(con, texto)
        b = self.legado(con, texto)
        for oid in (a, b):
            _marcar_incerto(f"outbox:{oid}", f"G{oid:07d}X", texto)
        aba = aba_padrao()
        with self.canal(aba):
            r = outbox.adotar_legado(con, texto=texto, origem="rastreador-ares", tipo="relatorio",
                                     entrega=f"relatorio:rastreador-ares:{envio.hash_texto(texto)}")
            outbox.drenar(con, rr.enviar_whatsapp)
        self.assertTrue(r and envio.e_incerto(r[1]), r)
        self.assertEqual((aba.disparos(), self.desfechos(con)), (0, [envio.DESFECHO_INCERTO] * 2))


# ============================================================================ decisao: ler o chat antes de disparar
class LeituraPreviaTest(R4):
    TEXTO = "CORPO_SINTETICO leitura previa"

    def test_tres_testemunhas_perdidas_nao_repetem(self):
        aba = aba_padrao()
        with envio.chave("relatorio:perda:1"):
            self.assertTrue(self.enviar(aba, self.TEXTO)[0])
            self.limpar_diario()
            ok, info = self.enviar(aba, self.TEXTO)
        self.assertTrue(ok, info)
        self.assertEqual((envio.codigo(info), aba.disparos()), (envio.CONFIRMADO, 1))
        self.assertEqual(envio.situacao("relatorio:perda:1").get("via"), "leitura_previa")

    def test_rotulo_de_reenvio_no_chat_e_reconhecido(self):
        aba = aba_padrao()
        aba.chats[LID]["msgs"].append({"id": f"true_{LID}_3EB0PREV01", "fromMe": True, "t": int(time.time()), "acks": [2],
                                       "body": f"\U0001f4ec *Reenvio* (a mensagem das 09:00 nao tinha saido na hora)\n\n{self.TEXTO}"})
        with envio.chave("relatorio:rotulo:1"):
            ok, info = self.enviar(aba, self.TEXTO)
        self.assertTrue(ok, info)
        self.assertEqual(aba.disparos(), 0)

    def test_mesmo_conteudo_de_outra_entrega_e_descartado(self):
        con = self.banco()
        aba = aba_padrao()
        with self.canal(aba):
            with envio.chave("candidato:61"):
                self.assertTrue(self.enviar(aba, self.TEXTO)[0])
            self.entregar_alerta(con, self.TEXTO, oferta_id=62, cid=62)
        self.assertEqual(aba.disparos(), 1)
        # S02-R5 (B6): `[duplicado]` nao e falha do canal e nao entra na fila (antes: uma linha `descartado_duplicata`)
        self.assertEqual(self.desfechos(con), [])
        # a mensagem ja e a prova de `candidato:61`: a outra entrega sai como duplicada, nunca como enviada nem confirmada
        self.assertEqual([r[0] for r in con.execute("SELECT modo FROM alertas")], ["duplicado"])
        self.assertIsNone(envio.situacao("candidato:62"))

    def test_mensagem_fora_da_janela_nao_bloqueia(self):
        aba = aba_padrao()
        aba.mensagem(LID, self.TEXTO, ack=2, t=int(time.time()) - 3 * 86400)
        ok, info = self.enviar(aba, self.TEXTO)
        self.assertTrue(ok, info)
        self.assertEqual(aba.disparos(), 1)

    def test_mensagem_de_outra_pessoa_nao_bloqueia(self):
        aba = aba_padrao()
        aba.mensagem(LID, self.TEXTO, from_me=False, ack=2)
        self.assertTrue(self.enviar(aba, self.TEXTO)[0])
        self.assertEqual(aba.disparos(), 1)

    def test_leitura_indisponivel_nao_dispara(self):
        for nome, efeito in (("nula", lambda: None), ("excecao", lambda: (_ for _ in ()).throw(RuntimeError("caiu")))):
            with self.subTest(nome):
                aba = aba_padrao()
                original = aba.js

                def js(a, _o=original, _e=efeito):
                    return _e() if a["op"] == "recentes" else _o(a)

                aba.js = js
                ok, info = self.enviar(aba, f"{self.TEXTO} {nome}", tentativas=1)
                self.assertFalse(ok)
                self.assertEqual((envio.codigo(info), aba.disparos()), (envio.SESSAO, 0), info)


if __name__ == "__main__":
    unittest.main()
