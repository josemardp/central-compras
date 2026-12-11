"""Testes unitarios das funcoes puras do rastreador de ares (sem rede/Zap)."""

import unittest

from scripts import rastrear_ares_bf as ra


class RastrearAresTest(unittest.TestCase):
    def test_parse_brl_flex_e_normalizar_cep(self):
        self.assertEqual(ra.parse_brl_flex("Entrega R$190 1 - 3 de Dezembro"), 190.0)
        self.assertEqual(ra.parse_brl_flex("R$ 2.569,00"), 2569.0)
        self.assertIsNone(ra.parse_brl_flex("Frete gratis"))
        self.assertEqual(ra.normalizar_cep("12345" + "-" + "678"), "12345678")
        with self.assertRaises(ValueError):
            ra.normalizar_cep("123")

    def test_detectar_alteracoes_sem_mudanca(self):
        snap = {
            "coletado_em": "2026-11-18 14:00",
            "modelos": {
                "elgin_12k": {"nome": "Elgin Eco Inverter III 12k", "melhor_preco": 1799.90, "melhor_onde": "Amazon"},
                "philco_18k": {"nome": "Philco Eco Inverter 18k", "melhor_preco": 2569.00, "melhor_onde": "Amazon"},
            },
        }
        self.assertEqual(ra.detectar_alteracoes(snap, snap), [])

    def test_detectar_alteracoes_preco(self):
        ant = {
            "coletado_em": "2026-11-18 08:00",
            "modelos": {
                "philco_18k": {"nome": "Philco Eco Inverter 18k", "melhor_preco": 2718.00, "melhor_onde": "WebContinental"},
            },
        }
        atu = {
            "coletado_em": "2026-11-18 14:00",
            "modelos": {
                "philco_18k": {"nome": "Philco Eco Inverter 18k", "melhor_preco": 2569.00, "melhor_onde": "Amazon"},
            },
        }
        mudancas = ra.detectar_alteracoes(atu, ant)
        texto = "\n".join(mudancas)
        self.assertIn("BAIXOU", texto)
        self.assertIn("2.569,00", texto)

    def test_montar_mensagem_ordena_por_menor_total_e_resume_vencedores(self):
        parc = ra._extrair_parcelas_texto("ou R$ 1.999,90 em ate 12x de R$ 166,75 sem juros")
        self.assertEqual(parc["parcelas_qtd"], 12)
        self.assertEqual(parc["parcela_valor"], 166.75)
        self.assertEqual(parc["preco_parcelado"], 1999.90)
        snap = {
            "coletado_em": "2026-11-18 15:30",
            "modelos": {
                "agratto_12k": {"nome": "Agratto Kyn Top 12k", "sku": "KNICST12F-02", "grupo": "12k", "melhor_preco": 1832.02, "melhor_onde": "Dufrio"},
                "elgin_12k": {
                    "nome": "Elgin Eco Inverter III 12k",
                    "sku": "HJFC12C2WGCG",
                    "grupo": "12k",
                    "melhor_preco": 1799.90,
                    "melhor_onde": "Amazon",
                    "melhor_parcelamento": "R$ 1.999,90 em ate 12x de R$ 166,75 s/ juros",
                    "melhor_18x_preco": 2189.0,
                    "melhor_18x_txt": "ML (WEBCARRIER): *R$ 2.189,00* em 18x de R$ 121,61 s/ juros Cartao MP / 12x de R$ 182,42 outros, frete gratis",
                    "amazon": {"cupons": ["70OFF"]},
                },
                "midea_lite_12k": {"nome": "Midea AirVolution Lite 12k", "sku": "42EBVCB12M5", "grupo": "12k", "melhor_preco": 1982.93, "melhor_onde": "Dufrio"},
                "midea_ecomaster_12k": {"nome": "Midea AI Ecomaster 12k", "sku": "42EZVCA12M5", "grupo": "12k", "melhor_preco": 2304.90, "melhor_onde": "Amazon"},
                "elgin_18k": {
                    "nome": "Elgin Eco Inverter III 18k",
                    "sku": "HJFC18C2WHCH",
                    "grupo": "18k",
                    "melhor_preco": 2727.35,
                    "melhor_onde": "Frigelar",
                    "melhor_18x_preco": 2919.0,
                    "melhor_18x_txt": "ML (WEBCARRIER): *R$ 2.919,00* em 18x de R$ 162,17 s/ juros Cartao MP, frete gratis",
                },
                "philco_18k": {
                    "nome": "Philco Eco Inverter 18k",
                    "sku": "PAC18FTW",
                    "grupo": "18k",
                    "melhor_preco": 2569.00,
                    "melhor_onde": "Amazon",
                    "melhor_parcelamento": "R$ 2.848,90 em ate 12x de R$ 233,25 s/ juros",
                    "melhor_18x_preco": 2699.0,
                    "melhor_18x_txt": "ML (WEBCARRIER): *R$ 2.699,00* em 18x de R$ 149,94 s/ juros Cartao MP, frete gratis",
                    "webcontinental": {"cupom_banner": "R$200"},
                },
            },
        }
        msg = ra.montar_mensagem(snap, None, primeira_vez=True)
        self.assertIn("❄️ *RASTREIO ARES", msg)
        self.assertIn("🥇 *Elgin Eco Inverter III 12k*", msg)
        self.assertIn("🥇 *Philco Eco Inverter 18k*", msg)
        self.assertIn("🏆 *RESUMO DOS 2 VENCEDORES*", msg)
        self.assertIn("12x de R$ 166,75 s/ juros", msg)
        self.assertIn("18x de R$ 149,94 s/ juros", msg)
        self.assertIn("⚖️ *Elgin 18k vs Philco:* +R$ 158,35", msg)


class Modo12kTest(unittest.TestCase):
    def test_melhor_12x_ignora_parcelamento_curto_e_frete_desconhecido(self):
        mod = {
            "amazon": {"parcelas_qtd": 12, "parcela_valor": 220.0, "total_parcelado": 2640.0, "frete_valor": 0.0, "vendedor": "Ar Certo"},
            "kabum": {"parcelas_qtd": 10, "parcela_valor": 200.0, "total_parcelado": 2000.0},  # 10x nao entra
            "frigelar": {"parcelas_qtd": 12, "parcela_valor": 150.0, "total_parcelado": None},  # sem frete: nao entra
            "ml_18x": {"preco": 2500.0, "frete_gratis": True, "vendedor": "WEBCARRIER",
                       "parcelas_outros_qtd": 12, "parcelas_outros_valor": 208.33},
        }
        total, txt = ra.melhor_12x(mod)
        self.assertEqual(total, 2500.0)
        self.assertIn("ML (WEBCARRIER)", txt)
        mod["ml_18x"]["frete_gratis"] = False
        total, txt = ra.melhor_12x(mod)
        self.assertEqual(total, 2640.0)
        self.assertIn("12x de R$ 220,00", txt)
        self.assertEqual(ra.melhor_12x({"kabum": mod["kabum"]}), (None, None))

    def test_midea_e_hisense_fora_do_modo_12k(self):
        # 05/12/2026: decisao do Josemar apos a pesquisa de reputacao (pos-venda ruim)
        self.assertEqual(
            ra.MODELOS_FORA_DO_12K, {"midea_lite_12k", "midea_ecomaster_12k", "midea_connect_12k", "hisense_12k"}
        )
        self.assertNotIn("tcl_12k", ra.MODELOS_FORA_DO_12K)

    def test_mensagem_12k_ordena_por_12x_e_omite_18k(self):
        snap = {
            "coletado_em": "2026-12-05 20:00",
            "modo": "12k",
            "modelos": {
                "tcl_12k": {"nome": "TCL BreezeIN AI 12k", "sku": "TAC-12CTG3-INV", "grupo": "12k",
                            "melhor_preco": 1999.0, "melhor_onde": "Amazon",
                            "melhor_12x_total": 2104.21, "melhor_12x_txt": "Amazon: *R$ 2.104,21* em 12x"},
                "elgin_12k": {"nome": "Elgin Eco Inverter III 12k", "sku": "HJFC12C2WGCG", "grupo": "12k",
                              "melhor_preco": 2299.0, "melhor_onde": "KaBuM",
                              "melhor_12x_total": 2636.0, "melhor_12x_txt": "Amazon: *R$ 2.636,00* em 12x"},
                "agratto_12k": {"nome": "Agratto Kyn Top 12k", "sku": "KNICST12F-02", "grupo": "12k",
                                "melhor_preco": 1972.06, "melhor_onde": "Dufrio"},
            },
        }
        msg = ra.montar_mensagem(snap, None, historico=[])
        self.assertIn("AR 12.000 BTU", msg)
        self.assertNotIn("18.000", msg)
        self.assertLess(msg.index("TCL BreezeIN"), msg.index("Elgin Eco Inverter III 12k"))
        # sem 12x fica por ultimo, mesmo sendo o mais barato a vista
        self.assertLess(msg.index("Elgin Eco Inverter III 12k"), msg.index("Agratto Kyn Top"))
        self.assertIn("CAMPEAO TECNICO", msg)
        self.assertIn("sem 12x com frete conhecido", msg)


if __name__ == "__main__":
    unittest.main()
