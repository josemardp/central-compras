"""Testes unitarios das funcoes puras do rastreador de robos (sem rede/Zap)."""

import contextlib
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from scripts import rastrear_robos_bf as rr


class RastrearRobosTest(unittest.TestCase):
    def test_parse_and_format_brl(self):
        self.assertEqual(rr.parse_brl("R$ 1.199,99 à vista"), 1199.99)
        self.assertEqual(rr.parse_brl("sem preco"), None)
        self.assertEqual(rr.fmt_brl(1199.99), "R$ 1.199,99")
        self.assertEqual(rr.fmt_brl(None), "indisponivel")

    def test_detectar_alteracoes_sem_mudanca(self):
        snap = {
            "coletado_em": "2026-11-18 08:00",
            "modelos": {
                "dreame_f10": {"nome": "Dreame F10", "melhor_preco": 1994.05, "melhor_onde": "Amazon"},
                "k800_pro_127v": {
                    "nome": "KaBuM K800 Pro 127V",
                    "melhor_preco": 1199.99,
                    "melhor_onde": "KaBuM",
                    "kabum_preto": {"cupom": "CASATECH10"},
                },
            },
        }
        self.assertEqual(rr.detectar_alteracoes(snap, snap), [])

    def test_detectar_alteracoes_queda_preco_e_cupom(self):
        ant = {
            "coletado_em": "2026-11-18 08:00",
            "modelos": {
                "dreame_f10": {"nome": "Dreame F10", "melhor_preco": 1994.05, "melhor_onde": "Amazon"},
                "k800_pro_127v": {
                    "nome": "KaBuM K800 Pro 127V",
                    "melhor_preco": 1199.99,
                    "melhor_onde": "KaBuM",
                    "kabum_preto": {"cupom": "CASATECH10"},
                },
            },
        }
        atu = {
            "coletado_em": "2026-11-18 14:00",
            "modelos": {
                "dreame_f10": {"nome": "Dreame F10", "melhor_preco": 1102.00, "melhor_onde": "Amazon"},
                "k800_pro_127v": {
                    "nome": "KaBuM K800 Pro 127V",
                    "melhor_preco": 959.00,
                    "melhor_onde": "KaBuM",
                    "kabum_preto": {"cupom": "20TAONOROBO"},
                },
            },
        }
        mudancas = rr.detectar_alteracoes(atu, ant)
        texto = "\n".join(mudancas)
        self.assertIn("BAIXOU", texto)
        self.assertIn("1.102,00", texto)
        self.assertIn("20TAONOROBO", texto)

    def test_montar_mensagem_tem_espacamento_e_emojis(self):
        snap = {
            "coletado_em": "2026-11-18 15:15",
            "modelos": {
                "dreame_f10": {"nome": "Dreame F10", "melhor_preco": 1994.05, "melhor_onde": "Amazon (DREAME LTDA)", "promobit": []},
                "k800_pro_127v": {"nome": "KaBuM K800 Pro 127V", "melhor_preco": 1199.99, "melhor_onde": "KaBuM Pix", "kabum_preto": {"cupom": "CASATECH10"}},
                "tapo_rv20_max": {"nome": "Tapo RV20 Max", "melhor_preco": 854.05, "melhor_onde": "Amazon (TNTinfoLoja)", "amazon": {"cupons": ["25PRIMEBF"]}},
                "xiaomi_s40c": {"nome": "Xiaomi S40C", "melhor_preco": 1165.83, "melhor_onde": "Amazon (J R C STORE)"},
            },
        }
        msg = rr.montar_mensagem(snap, snap)
        self.assertIn("🥇 *Dreame F10*", msg)
        self.assertIn("\n\n🥈 *KaBuM K800 Pro 127V*", msg)
        self.assertIn("🔴 *R$ 1.994,05*", msg)
        self.assertIn("🟢 *R$ 1.199,99*", msg)

    def test_parse_usd_e_resumir_ofertas_cp(self):
        self.assertEqual(rr.parse_usd("US$ 225,00 R$ 1.327,50"), 225.0)
        self.assertEqual(rr.fmt_usd(214.0), "US$ 214,00")
        ofertas_raw = [
            {"loja": "Visãovip", "text": "Xiaomi S40 Pro (Recondicionado) Código: 1 US$ 199,00 R$ 1.174,10"},
            {"loja": "Cellshop", "text": "Xiaomi S40 Pro (Caixa Feia) Código: 2 US$ 210,00 R$ 1.239,00"},
            {"loja": "MultiPass", "text": "Xiaomi S40 Pro BHR089REU Código: 3 US$ 214,00 R$ 1.262,60"},
            {"loja": "Nissei", "text": "Xiaomi S40 Pro BHR0890US Código: 4 US$ 225,00"},
        ]
        res = rr._resumir_ofertas_cp(ofertas_raw, dolar_hoje=5.90)
        self.assertEqual(res["qtd_ofertas"], 4)
        self.assertEqual(res["menor_novo"]["loja"], "MultiPass")
        self.assertEqual(res["menor_novo"]["preco_brl"], 1262.60)
        self.assertEqual(res["menor_geral"]["loja"], "Visãovip")
        self.assertTrue(res["menor_geral"]["avaria_ou_recond"])
        self.assertEqual(res["menor_grandes"]["loja"], "Nissei")
        self.assertEqual(res["menor_grandes"]["preco_brl"], 1327.50)

    def test_montar_mensagem_inclui_s40_pro_paraguai(self):
        snap = {
            "coletado_em": "2026-11-19 18:30",
            "modelos": {
                "dreame_f10": {"nome": "Dreame F10", "melhor_preco": 1994.05, "melhor_onde": "Amazon (DREAME LTDA)", "promobit": []},
                "k800_pro_127v": {"nome": "KaBuM K800 Pro 127V", "melhor_preco": 1199.99, "melhor_onde": "KaBuM Pix", "kabum_preto": {"cupom": "CASATECH10"}},
                "tapo_rv20_max": {"nome": "Tapo RV20 Max", "melhor_preco": 854.05, "melhor_onde": "Amazon (TNTinfoLoja)", "amazon": {"cupons": []}},
                "xiaomi_s40c": {"nome": "Xiaomi S40C", "melhor_preco": 1165.83, "melhor_onde": "Amazon (J R C STORE)"},
                "xiaomi_s40_pro_py": {
                    "nome": "Xiaomi S40 Pro (Paraguai)",
                    "melhor_preco": 1262.60,
                    "melhor_onde": "Compras PY/MultiPass (US$ 214,00)",
                    "compras_paraguai": {
                        "dolar_hoje": 5.90,
                        "qtd_ofertas": 42,
                        "menor_grandes": {"loja": "Madrid Center", "preco_usd": 225.0, "preco_brl": 1327.50},
                        "menor_geral": {"loja": "Visãovip", "preco_usd": 199.0, "preco_brl": 1174.10, "avaria_ou_recond": True},
                    },
                },
            },
        }
        msg = rr.montar_mensagem(snap, None)
        self.assertIn("5️⃣ *Xiaomi S40 Pro (Paraguai)*", msg)
        self.assertIn("Compras PY/MultiPass (US$ 214,00)", msg)
        self.assertIn("64,90 mais barato* que 19/11", msg)
        self.assertIn("Dolar CP: R$ 5,90", msg)
        self.assertIn("Grandes CDE: *R$ 1.327,50* (Madrid Center · US$ 225,00)", msg)
        self.assertIn("Recond.: R$ 1.174,10 (Visãovip · US$ 199,00)", msg)

    def test_montar_mensagem_inclui_s40_pro_brasil(self):
        snap = {
            "coletado_em": "2026-11-27 08:00",
            "modelos": {
                "dreame_f10": {"nome": "Dreame F10", "melhor_preco": 1994.05, "melhor_onde": "Amazon (DREAME LTDA)", "promobit": []},
                "k800_pro_127v": {"nome": "KaBuM K800 Pro 127V", "melhor_preco": 923.99, "melhor_onde": "Amazon 127V", "kabum_preto": {}},
                "tapo_rv20_max": {"nome": "Tapo RV20 Max", "melhor_preco": 853.10, "melhor_onde": "Amazon (Brasil Inter)", "amazon": {"cupons": []}},
                "xiaomi_s40c": {"nome": "Xiaomi S40C", "melhor_preco": 1140.00, "melhor_onde": "Amazon (PACMAGAZZINE)"},
                "xiaomi_s40_pro_py": {"nome": "Xiaomi S40 Pro (Paraguai)", "melhor_preco": 1262.54, "melhor_onde": "Compras PY/Prime Shop (US$ 213,99)", "compras_paraguai": {}},
                "xiaomi_s40_pro_br": {
                    "nome": "Xiaomi S40 Pro (Brasil)",
                    "melhor_preco": 1870.00,
                    "melhor_onde": "Mercado Livre (Pix)",
                    "amazon": {"preco": 1935.15, "vendedor": "Jr Eletro"},
                    "ml_vitrine": {"preco": 1870.00},
                    "promobit": [{"preco": 1545.00, "href": "https://www.promobit.com.br/x"}],
                },
            },
        }
        msg = rr.montar_mensagem(snap, None)
        self.assertIn("6️⃣ *Xiaomi S40 Pro (Brasil)*", msg)
        self.assertIn("Mercado Livre (Pix)", msg)
        self.assertIn("🏪 Outras lojas: Amazon: R$ 1.935,15 (Jr Eletro)", msg)
        self.assertIn("🔥 Alerta Promobit: *R$ 1.545,00* (checar se ativo)", msg)

    def test_enviar_whatsapp_adquire_e_solta_posse_inclusive_em_falha(self):
        chamadas = []

        def fake_run(cmd, **kwargs):
            chamadas.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with (
            mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)),
            mock.patch.object(rr.trava, "aguardar", return_value=contextlib.nullcontext()),
            mock.patch.object(rr.subprocess, "run", side_effect=fake_run),
            mock.patch.object(rr, "_enviar_com_retentativas", return_value=(False, "falha simulada")),
        ):
            ok, info = rr.enviar_whatsapp("oi")

        self.assertFalse(ok)
        self.assertEqual(info, "falha simulada")
        self.assertEqual([c[2] for c in chamadas], ["pegar", "soltar"])

        chamadas.clear()
        with (
            mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)),
            mock.patch.object(rr.trava, "aguardar", return_value=contextlib.nullcontext()),
            mock.patch.object(rr.subprocess, "run", side_effect=fake_run),
            mock.patch.object(rr, "_enviar_com_retentativas", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaises(RuntimeError):
                rr.enviar_whatsapp("oi")

        self.assertEqual([c[2] for c in chamadas], ["pegar", "soltar"])

    def test_enviar_whatsapp_aborta_quando_posse_ocupada(self):
        recusado = subprocess.CompletedProcess([], 2, stdout="RECUSADO: ocupado", stderr="")
        with (
            mock.patch.object(rr, "ZAP_POSSE_PY", Path(__file__)),
            mock.patch.object(rr.subprocess, "run", return_value=recusado),
        ):
            ok_posse, msg = rr._adquirir_posse_zap("teste", espera_max_s=0, intervalo_s=0.01)

        self.assertFalse(ok_posse)
        self.assertIn("RECUSADO", msg)

        with (
            mock.patch.object(rr.trava, "aguardar", return_value=contextlib.nullcontext()),
            mock.patch.object(rr, "_adquirir_posse_zap", return_value=(False, "RECUSADO: ocupado")),
            mock.patch.object(rr, "_enviar_com_retentativas") as mock_envio,
            mock.patch.object(rr, "_soltar_posse_zap") as mock_soltar,
        ):
            ok, info = rr.enviar_whatsapp("oi")

        self.assertFalse(ok)
        self.assertIn("RECUSADO", info)
        mock_envio.assert_not_called()
        mock_soltar.assert_not_called()

    def test_enviar_uma_vez_aborta_se_cabecalho_mudar_antes_do_enter(self):
        class FakeLocator:
            def __init__(self, inner_texts=None, count_val=1, text_val=""):
                self._inner_texts = inner_texts or []
                self._count = count_val
                self._text = text_val
                self.first = self

            def count(self):
                return self._count

            def inner_text(self):
                return self._text() if callable(self._text) else self._text

            def click(self):
                pass

            def locator(self, _sel):
                return self

            def all_inner_texts(self):
                return self._inner_texts

        headers = iter(["Anotacoes", "Anotacoes", "Mocidade e irmandade"])
        pressionadas = []

        class FakeKeyboard:
            def press(self, key):
                pressionadas.append(key)

            def insert_text(self, _txt):
                pass

        box = FakeLocator(inner_texts=["linha 1"])
        header_loc = FakeLocator(count_val=1, text_val=lambda: next(headers))

        class FakePage:
            url = "https://web.whatsapp.com/"
            keyboard = FakeKeyboard()

            def locator(self, sel):
                if sel == "#main header":
                    return header_loc
                if sel == '#main footer div[contenteditable="true"]':
                    return box
                return FakeLocator()

            def wait_for_selector(self, *_args, **_kwargs):
                pass

        class FakeCtx:
            pages = [FakePage()]

        class FakeBrowser:
            contexts = [FakeCtx()]

        class FakePlaywright:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            class chromium:
                @staticmethod
                def connect_over_cdp(_url):
                    return FakeBrowser()

        with (
            mock.patch.object(rr, "carregar_destino_config", return_value="Anotacoes"),
            mock.patch.object(rr, "sync_playwright", return_value=FakePlaywright()),
        ):
            ok, info = rr._enviar_uma_vez(["linha 1"])

        self.assertFalse(ok)
        self.assertIn("Cabecalho mudou antes do envio", info)
        self.assertNotIn("Enter", pressionadas)
        self.assertEqual(pressionadas[-2:], ["Control+A", "Backspace"])


if __name__ == "__main__":
    unittest.main()
