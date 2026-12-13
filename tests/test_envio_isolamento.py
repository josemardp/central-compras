"""S02: falha do WhatsApp nao derruba a coleta nem perde relatorio (antes/depois).

Usa so a API que ja existia antes da S02 (varredura.executar, ciclo.executar_ciclo, outbox, rr.enviar_whatsapp), para que o mesmo
arquivo rode contra o codigo antigo (falha) e contra o novo (passa). Dados sinteticos, pasta privada temporaria, sem WhatsApp.
"""

import contextlib
import io
import datetime as dt
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radar import ciclo, db, outbox, varredura
from scripts import rastrear_robos_bf as rr

AGORA = dt.datetime(2026, 12, 13, 10, 0)


def _estoura_zap_vivo(*a, **k):
    raise subprocess.TimeoutExpired(a[0] if a else "node", 90)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        for p in (mock.patch.dict(os.environ, {"CENTRAL_COMPRAS_DADOS_PRIVADOS": self._tmp.name}),
                  mock.patch.object(rr, "ZAP_POSSE_PY", Path(self._tmp.name) / "sem-posse.py"),
                  mock.patch.object(rr, "ZAP_VIVO_JS", Path(__file__)),          # "existe": o ramo do node roda
                  mock.patch.object(rr.subprocess, "run", side_effect=_estoura_zap_vivo),
                  mock.patch.object(rr.time, "sleep", lambda *_: None),
                  # Posse da aba simulada explicitamente (S02-R1): sem ela o envio nem chega ao zap-vivo.
                  mock.patch.object(rr, "_adquirir_posse_zap", return_value=(True, "posse simulada")),
                  mock.patch.object(rr, "_soltar_posse_zap")):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

    def itens(self):
        con = db.abrir()
        try:
            return [dict(r) for r in con.execute("SELECT id, origem, tentativas, desfecho, enviado_em FROM outbox ORDER BY id")]
        finally:
            con.close()


class VarreduraColetaApesarDaFilaTest(Base):
    """Relatorio pendente + transporte com tempo esgotado + coletor falso: a coleta tem de acontecer."""

    def _rodar(self, enviar_fn):
        con = db.abrir()
        outbox.enfileirar(con, "RELATORIO PENDENTE SINTETICO", "rastreador-ares", "falha anterior", agora_dt=AGORA - dt.timedelta(minutes=30))
        con.close()
        coletas = []
        impresso = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k: impresso.append(" ".join(map(str, a)))):
            varredura.executar(enviar=True, enviar_fn=enviar_fn, coletores={"falsa": lambda cfg: coletas.append(1) or []},
                               fontes_cfg={"falsa": {}}, agora=AGORA)
        return coletas, impresso

    def test_transporte_com_tempo_esgotado_nao_impede_coleta_nem_perde_item(self):
        coletas, impresso = self._rodar(rr.enviar_whatsapp)
        self.assertEqual(coletas, [1], "a fonte precisa ser consultada mesmo com o WhatsApp fora")
        itens = self.itens()
        self.assertEqual(len(itens), 1)
        self.assertIsNone(itens[0]["desfecho"], "falha antes do Enter: o item continua pendente")
        self.assertIsNone(itens[0]["enviado_em"])
        self.assertTrue(any("[fila]" in linha and "ok=False" in linha for linha in impresso), "motivo visivel no log")

    def test_drenagem_quebrada_nao_impede_coleta(self):
        with mock.patch.object(outbox, "drenar", side_effect=sqlite3.OperationalError("database is locked")):
            coletas, impresso = self._rodar(lambda t: (True, "ok"))
        self.assertEqual(coletas, [1])
        self.assertTrue(any("drenagem" in linha for linha in impresso))
        self.assertEqual(len(self.itens()), 1)


class CanalNuncaLevantaTest(Base):
    def test_c3_tempo_esgotado_no_zap_vivo_vira_tupla(self):
        r = rr.enviar_whatsapp("RELATORIO")
        self.assertIsInstance(r, tuple)
        ok, info = r
        self.assertFalse(ok)
        self.assertIn("tempo", info.lower())

    def test_falha_antes_do_envio_entra_na_fila_uma_vez(self):
        estado = Path(self._tmp.name) / "estado.json"
        hist = Path(self._tmp.name) / "hist.jsonl"
        with mock.patch("builtins.print"), mock.patch.object(ciclo.maquina, "pode_rodar", return_value=(True, "")), \
                contextlib.redirect_stderr(io.StringIO()):
            codigo = ciclo.executar_ciclo(rotulo="ares", origem="rastreador-ares", coletar=lambda: {"modelos": {}},
                                          montar_mensagem=lambda *a, **k: "RELATORIO SINTETICO", estado_path=estado, hist_path=hist,
                                          enviar_zap=True, enviar_fn=rr.enviar_whatsapp, persistir=False, pausa_retentativa_s=-1)
        self.assertEqual(codigo, 1)
        itens = self.itens()
        self.assertEqual(len(itens), 1, "exatamente um item na fila")
        self.assertIsNone(itens[0]["desfecho"])
        con = db.abrir()
        with mock.patch("builtins.print"):
            outbox.drenar(con, rr.enviar_whatsapp, agora_dt=AGORA)
        con.close()
        itens = self.itens()
        self.assertEqual(len(itens), 1, "o reenvio que falha nao cria item novo")
        self.assertEqual(itens[0]["tentativas"], 2)


if __name__ == "__main__":
    unittest.main()
