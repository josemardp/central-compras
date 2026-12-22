"""Rastreador diario de precos dos robos aspiradores (4 no Brasil + S40 Pro Paraguai).

Coleta precos e cupons em fontes publicas (Amazon, KaBuM, Zoom, Promobit e
Compras Paraguai), compara com a rodada anterior e com a referencia inicial,
salva historico fora do Git (~/.central-compras/dados-privados/rastreador-robos/)
e opcionalmente envia o resumo pelo WhatsApp das IAs (nav-zap, CDP 9230).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

_RAIZ_REPO = Path(__file__).resolve().parents[1]
if str(_RAIZ_REPO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_REPO))
from radar import ciclo, correcoes, envio, trava  # noqa: E402

PRIVADO_DIR = Path.home() / ".central-compras" / "dados-privados" / "rastreador-robos"
CONFIG_PATH = PRIVADO_DIR / "config.json"
ESTADO_PATH = PRIVADO_DIR / "estado.json"
HIST_PATH = PRIVADO_DIR / "historico.jsonl"
ZAP_VIVO_JS = Path(r"C:\projetos\skills-pessoais\zap-vivo.mjs")
ZAP_POSSE_PY = Path(r"C:\projetos\skills-pessoais\nav-missao\scripts\zap-posse.py")
CDP_URL = "http://127.0.0.1:9230"

BASELINE_14_11 = {
    "dreame_f10": {"nome": "Dreame F10", "preco": 1102.00, "nota": "Amazon (Dreame Ltda)"},
    "k800_pro_127v": {"nome": "KaBuM K800 Pro 127V", "preco": 1199.99, "nota": "KaBuM Pix"},
    "tapo_rv20_max": {"nome": "Tapo RV20 Max", "preco": 854.05, "nota": "Amazon (TNTinfoLoja)"},
    "xiaomi_s40c": {"nome": "Xiaomi S40C", "preco": 912.63, "nota": "ML (urbantechcia)"},
    "xiaomi_s40_pro_py": {
        "nome": "Xiaomi S40 Pro (Paraguai)",
        "preco": 1327.50,
        "ref_label": "19/11",
        "nota": "Compras PY US$ 225,00 (lojas CDE)",
    },
    "xiaomi_s40_pro_br": {
        "nome": "Xiaomi S40 Pro (Brasil)",
        "preco": 1870.00,
        "ref_label": "26/11",
        "nota": "ML Pix (vitrine) / Amazon R$ 1.935,15",
    },
}

LOJAS_GRANDES_PY = (
    "madrid center",
    "mega eletronicos",
    "mega eletrônicos",
    "nissei",
    "shopping china",
    "cellshop",
    "new zone",
    "atacado connect",
)

CP_S40_PRO_URL = "https://www.comprasparaguai.com.br/robo-de-limpeza-xiaomi-robot-vacuum-s40-pro-bivolt_66296/"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def parse_brl(texto: str) -> float | None:
    m = re.search(r"R\$\s*([\d\.]+,\d{2})", texto or "")
    if not m:
        return None
    val = m.group(1).replace(".", "").replace(",", ".")
    try:
        return float(val)
    except ValueError:
        return None


def fmt_brl(val: float | None) -> str:
    if val is None:
        return "indisponivel"
    s = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


def parse_usd(texto: str) -> float | None:
    m = re.search(r"US\$\s*([\d\.]+,\d{2})", texto or "")
    if not m:
        return None
    val = m.group(1).replace(".", "").replace(",", ".")
    try:
        return float(val)
    except ValueError:
        return None


def fmt_usd(val: float | None) -> str:
    if val is None:
        return "US$ n/d"
    s = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"US$ {s}"


def extrair_amazon(page: Any, url: str) -> dict[str, Any]:
    res: dict[str, Any] = {"url": url, "preco": None, "frete": None, "vendedor": None, "cupons": [], "estoque": None}
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(2200)
        buybox_txt = page.locator("#desktop_buybox").inner_text() if page.locator("#desktop_buybox").count() else ""
        core_txt = page.locator("#corePrice_feature_div").first.inner_text() if page.locator("#corePrice_feature_div").count() else ""
        preco = parse_brl(core_txt) or parse_brl(buybox_txt)
        vendedor = None
        if "Vendido por" in buybox_txt:
            m = re.search(r"Vendido por\s*\n?\s*([^\n]+)", buybox_txt)
            if m:
                vendedor = m.group(1).lstrip(": ").strip()
        elif "Enviado / Vendido" in buybox_txt:
            m = re.search(r"Enviado / Vendido\s*\n?\s*([^\n]+)", buybox_txt)
            if m:
                vendedor = m.group(1).lstrip(": ").strip()

        promo_texts = page.locator(
            "#promoPriceBlockMessage_feature_div, #couponBadgeRegularVpc, .promoPriceBlockMessage"
        ).all_inner_texts()
        cupons = sorted(set(re.findall(r"\b(?:[A-Z0-9]{4,14})\b", " ".join(promo_texts))))
        cupons = [
            c
            for c in cupons
            if not c.isdigit() and (any(ch.isdigit() for ch in c) or "BF" in c or "OFF" in c or "PRIME" in c)
        ]

        # Se nao houver preco no buybox principal, abre "Ver todas as opcoes de compra" (AOD)
        if preco is None and page.locator("#buybox-see-all-buying-choices a").count():
            page.locator("#buybox-see-all-buying-choices a").first.click()
            page.wait_for_timeout(2500)
            if page.locator("#aod-offer-list").count():
                aod_txt = page.locator("#aod-offer-list").inner_text()
                preco = parse_brl(aod_txt)
                m_vend = re.search(r"Vendido por\s*\n?\s*([^\n]+)", aod_txt)
                if m_vend:
                    vendedor = m_vend.group(1).strip()
                m_frete = re.search(r"Entrega\s+(GRÁTIS|R\$\s*[\d\.]+,\d{2})", aod_txt)
                if m_frete:
                    res["frete"] = m_frete.group(1).strip()

        if res["frete"] is None:
            if "Entrega GRÁTIS" in buybox_txt:
                res["frete"] = "Gratis"
            else:
                mf = re.search(r"Entrega\s+(R\$\s*[\d\.]+,\d{2})", buybox_txt)
                if mf:
                    res["frete"] = mf.group(1).strip()

        if "Em estoque" in buybox_txt:
            res["estoque"] = "Em estoque"
        else:
            me = re.search(r"Somente \d+ em estoque", buybox_txt)
            if me:
                res["estoque"] = me.group(0)

        res["preco"] = preco
        res["vendedor"] = vendedor
        res["cupons"] = cupons
    except Exception as exc:
        res["erro"] = str(exc)[:180]
    return res


def extrair_kabum(page: Any, url: str) -> dict[str, Any]:
    res: dict[str, Any] = {"url": url, "preco_pix": None, "preco_10x": None, "vendedor": None, "cupom": None, "disponivel": None}
    try:
        page.goto(url, wait_until="load", timeout=25000)
        page.wait_for_timeout(2500)
        next_data = page.evaluate("""() => {
            const el = document.querySelector('#__NEXT_DATA__');
            let prod = null;
            if (el) {
                const d = JSON.parse(el.textContent);
                const p = d?.props?.pageProps?.product;
                if (p) {
                    prod = {
                        available: p.available,
                        price: p.price,
                        sellerName: p.sellerName,
                        offer: p.offer || null
                    };
                }
            }
            let pixValue = null;
            const nf = document.querySelector('number-flow-react');
            if (nf) {
                try {
                    const dataAttr = JSON.parse(nf.getAttribute('data') || '{}');
                    if (typeof dataAttr.value === 'number') pixValue = dataAttr.value;
                } catch {}
            }
            return { prod, pixValue };
        }""")
        body = page.inner_text("body")
        cupom = None
        m_cup = re.search(r"Use o cupom\s+([A-Z0-9]+)", body)
        if m_cup:
            cupom = m_cup.group(1)
        else:
            m_cup2 = re.search(r"CUPOM\s*\n\s*([A-Z0-9]{4,20})", body)
            if m_cup2:
                cupom = m_cup2.group(1)

        prod = next_data.get("prod") if next_data else None
        pix_val = next_data.get("pixValue") if next_data else None
        if prod:
            res["disponivel"] = bool(prod.get("available"))
            res["preco_10x"] = prod.get("price")
            res["vendedor"] = prod.get("sellerName")
            if isinstance(prod.get("offer"), dict):
                res["estoque_oferta"] = prod["offer"].get("quantity")
        res["preco_pix"] = pix_val or (prod.get("price") if prod else None)
        res["cupom"] = cupom
    except Exception as exc:
        res["erro"] = str(exc)[:180]
    return res


def extrair_zoom(page: Any, url: str) -> dict[str, Any]:
    res: dict[str, Any] = {"url": url, "menor_preco": None, "loja": None}
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(2000)
        body = page.inner_text("body")
        m = re.search(
            r"Menor preço.*?R\$\s*([\d\.]+,\d{2})à vista.*?(?:Ir à loja|Comprar)\s*\|\s*|Menor preço\s*\n(?:[^\n]*\n){0,4}?R\$\s*([\d\.]+,\d{2})",
            body,
        )
        m2 = re.search(r"Menor preço[\s\S]{0,200}?R\$\s*([\d\.]+,\d{2})à vista([\s\S]{0,160}?)(?:Ir à loja|Comprar)", body)
        if m2:
            res["menor_preco"] = parse_brl("R$ " + m2.group(1))
            tail = [l.strip() for l in m2.group(2).splitlines() if l.strip()]
            if tail:
                res["loja"] = tail[-1]
        elif m:
            raw = m.group(1) or m.group(2)
            res["menor_preco"] = parse_brl("R$ " + raw)
    except Exception as exc:
        res["erro"] = str(exc)[:180]
    return res


def extrair_promobit(page: Any, query: str, termo_filtro: str) -> list[dict[str, Any]]:
    ofertas: list[dict[str, Any]] = []
    try:
        url = f"https://www.promobit.com.br/buscar/?q={query}"
        page.goto(url, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1800)
        raw_items = page.evaluate(
            """(kw) => {
            const out = [];
            const re = new RegExp(kw, 'i');
            for (const a of document.querySelectorAll('a[href*="/oferta/"]')) {
                let node = a;
                for (let step = 0; step < 4 && node.parentElement; step++) {
                    const t = (node.parentElement.innerText || '').trim();
                    if (t.length > 360) break;
                    node = node.parentElement;
                }
                const txt = (node.innerText || a.innerText || '').replace(/\\s+/g, ' ').trim();
                if (!re.test(txt) && !re.test(a.href)) continue;
                out.push({ href: a.href, text: txt.slice(0, 260) });
            }
            return out;
        }""",
            termo_filtro,
        )
        seen = set()
        for it in raw_items:
            if it["href"] in seen:
                continue
            seen.add(it["href"])
            precos_raw = re.findall(r"R\$\s*([\d\.]+,\d{2})", it["text"])
            precos = [parse_brl("R$ " + p_str) for p_str in precos_raw]
            precos_validos = [pv for pv in precos if pv is not None]
            preco = min(precos_validos) if precos_validos else None
            ofertas.append({"href": it["href"], "preco": preco, "texto": it["text"][:180]})
            if len(ofertas) >= 3:
                break
    except Exception as exc:
        ofertas.append({"erro": str(exc)[:150]})
    return ofertas


def _resumir_ofertas_cp(
    ofertas_raw: list[dict[str, Any]],
    dolar_hoje: float | None = None,
) -> dict[str, Any]:
    """Normaliza e seleciona menor oferta nova, geral e das grandes lojas CDE."""
    ofertas: list[dict[str, Any]] = []
    for item in ofertas_raw:
        texto = item.get("text") or ""
        loja = (item.get("loja") or "").strip() or "loja n/d"
        usd = parse_usd(texto)
        brl = parse_brl(texto)
        if brl is None and usd is not None and dolar_hoje is not None:
            brl = round(usd * dolar_hoje, 2)
        if brl is None:
            continue
        avaria = bool(
            re.search(
                r"recondicionad|refurbished|usad[oa]|vitrine|caixa\s*(feia|danificada)",
                texto,
                re.I,
            )
        )
        ofertas.append(
            {
                "loja": loja,
                "preco_usd": usd,
                "preco_brl": brl,
                "avaria_ou_recond": avaria,
                "titulo": texto.split("Código:")[0].strip()[:120],
            }
        )

    novas = [o for o in ofertas if not o["avaria_ou_recond"]]
    grandes = [o for o in novas if o["loja"].lower() in LOJAS_GRANDES_PY]
    return {
        "qtd_ofertas": len(ofertas),
        "menor_novo": min(novas, key=lambda o: o["preco_brl"]) if novas else None,
        "menor_geral": min(ofertas, key=lambda o: o["preco_brl"]) if ofertas else None,
        "menor_grandes": min(grandes, key=lambda o: o["preco_brl"]) if grandes else None,
    }


def extrair_compras_paraguai(page: Any, url: str) -> dict[str, Any]:
    """Coleta cotacoes no Compras Paraguai (dolar, menor novo, recondicionado e grandes lojas)."""
    res: dict[str, Any] = {
        "url": url,
        "dolar_hoje": None,
        "qtd_ofertas": 0,
        "menor_novo": None,
        "menor_geral": None,
        "menor_grandes": None,
    }
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(2500)
        body = page.inner_text("body")
        m_dol = re.search(r"Dólar hoje:\s*\n?\s*R\$\s*([\d\.]+,\d{2})", body)
        dolar_hoje = parse_brl("R$ " + m_dol.group(1)) if m_dol else None
        raw = page.evaluate("""() => {
            const out = [];
            document.querySelectorAll('.promocao-produtos-item.tem-linha-de-acoes').forEach(el => {
                const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                const imgs = Array.from(el.querySelectorAll('img')).map(i => i.alt || i.title || '').filter(Boolean);
                const loja = imgs.length ? imgs[imgs.length - 1] : '';
                out.push({loja, text});
            });
            return out;
        }""")
        resumo = _resumir_ofertas_cp(raw or [], dolar_hoje=dolar_hoje)
        res["dolar_hoje"] = dolar_hoje
        res.update(resumo)
    except Exception as exc:
        res["erro"] = str(exc)[:180]
    return res


def extrair_ml_vitrine_s40_pro(page: Any) -> dict[str, Any]:
    """Coleta menor preco a vista/Pix do Xiaomi S40 Pro na vitrine publica do ML (sem quebrar se o ML pedir login)."""
    res: dict[str, Any] = {"url": "https://meli.la/2xCjJ3p", "preco": None}
    try:
        page.goto(res["url"], wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(2000)
        textos = page.evaluate("""() => {
            const sels = ['.poly-card', '.ui-recommendations-card', '.andes-card', 'li', 'article'];
            const out = [];
            for (const sel of sels) {
                document.querySelectorAll(sel).forEach(el => {
                    const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (t.length >= 30 && t.length <= 500 && /s40\\s*pro/i.test(t)) out.push(t);
                });
                if (out.length) break;
            }
            return out;
        }""")
        precos_cards: list[float] = []
        for txt in textos or []:
            if re.search(r"s40c|10\.?000\s*pa|filtro|escova|pano|refil|kit|acess[oó]rio", txt, re.I):
                continue
            # Extrai valores com ou sem centavos ("R$ 1.870" ou "R$ 1.870,00"), ignorando parcelas (< 950)
            brutos = re.findall(r"R\$\s*([\d\.]+(?:,\d{2})?)", txt)
            candidatos_card: list[float] = []
            for b in brutos:
                s = b.replace(".", "").replace(",", ".")
                try:
                    v = float(s)
                except ValueError:
                    continue
                if 950.0 <= v <= 4500.0:
                    candidatos_card.append(v)
            if candidatos_card:
                precos_cards.append(min(candidatos_card))
        if precos_cards:
            res["preco"] = min(precos_cards)
    except Exception as exc:
        # Usa chave `aviso_ml` em vez de `erro` para bloqueio/timeout do ML nao marcar a rodada inteira como degradada
        res["aviso_ml"] = str(exc)[:140]
    return res


def coletar_precos() -> dict[str, Any]:
    agora = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    dados: dict[str, Any] = {"coletado_em": agora, "modelos": {}}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome",
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 900},
            locale="pt-BR",
            user_agent=USER_AGENT,
        )
        page = ctx.new_page()

        # 1. Dreame F10
        f10_amz = extrair_amazon(page, "https://www.amazon.com.br/dp/B0GYZ4NHB3")
        f10_prom = extrair_promobit(page, "dreame+f10", r"dreame\s*f10")
        dados["modelos"]["dreame_f10"] = {
            "nome": "Dreame F10",
            "amazon": f10_amz,
            "promobit": f10_prom,
            "melhor_preco": f10_amz.get("preco"),
            "melhor_onde": f"Amazon ({f10_amz.get('vendedor') or 'n/d'})",
        }

        # 2. KaBuM K800 Pro 127V
        k800_preto = extrair_kabum(
            page,
            "https://www.kabum.com.br/produto/1007406/robo-aspirador-kabum-smart-k800-pro-mapeamento-laser-autolimpante-13000pa-127v-preto-ksar81010pt",
        )
        k800_branco = extrair_kabum(
            page,
            "https://www.kabum.com.br/produto/1007407/robo-aspirador-e-passa-pano-kabum-smart-k800-pro-mapeia-a-laser-autolimpante-recarga-automatica-13000pa-app-127v-branco-ksar81010br",
        )
        k800_amz = extrair_amazon(page, "https://www.amazon.com.br/dp/B0HCZVJ6M1")
        k800_prom = extrair_promobit(page, "k800+pro", r"k800\s*pro")
        cand_k800 = []
        if k800_preto.get("preco_pix"):
            cand_k800.append((k800_preto["preco_pix"], f"KaBuM Preto 127V Pix (cupom {k800_preto.get('cupom') or 'sem'})"))
        if k800_branco.get("preco_pix"):
            cand_k800.append((k800_branco["preco_pix"], f"KaBuM Branco 127V Pix (cupom {k800_branco.get('cupom') or 'sem'})"))
        if k800_amz.get("preco"):
            frete_amz = parse_brl(k800_amz.get("frete") or "") or 0.0
            cand_k800.append((k800_amz["preco"] + frete_amz, f"Amazon 127V ({k800_amz.get('vendedor') or 'n/d'} + frete {k800_amz.get('frete') or 'n/d'})"))
        melhor_k800 = min(cand_k800, key=lambda x: x[0]) if cand_k800 else (None, "indisponivel")
        dados["modelos"]["k800_pro_127v"] = {
            "nome": "KaBuM K800 Pro 127V",
            "kabum_preto": k800_preto,
            "kabum_branco": k800_branco,
            "amazon_127v": k800_amz,
            "promobit": k800_prom,
            "melhor_preco": melhor_k800[0],
            "melhor_onde": melhor_k800[1],
        }

        # 3. Tapo RV20 Max
        tapo_amz = extrair_amazon(page, "https://www.amazon.com.br/dp/B0DQYJRS5R")
        tapo_kbm = extrair_kabum(
            page,
            "https://www.kabum.com.br/produto/885340/robo-aspirador-de-po-e-mop-tp-link-tapo-rv20-max-aspira-passa-pano-hiper-succao-smart-bivolt-preto",
        )
        tapo_zoom = extrair_zoom(page, "https://www.zoom.com.br/aspirador-po-agua/aspirador-de-po-portatil-robo-tp-link")
        cand_tapo = []
        if tapo_amz.get("preco"):
            cand_tapo.append((tapo_amz["preco"], f"Amazon ({tapo_amz.get('vendedor') or 'n/d'})"))
        if tapo_kbm.get("preco_pix"):
            cand_tapo.append((tapo_kbm["preco_pix"], f"KaBuM ({tapo_kbm.get('vendedor') or 'n/d'})"))
        melhor_tapo = min(cand_tapo, key=lambda x: x[0]) if cand_tapo else (None, "indisponivel")
        dados["modelos"]["tapo_rv20_max"] = {
            "nome": "Tapo RV20 Max",
            "amazon": tapo_amz,
            "kabum": tapo_kbm,
            "zoom": tapo_zoom,
            "melhor_preco": melhor_tapo[0],
            "melhor_onde": melhor_tapo[1],
        }

        # 4. Xiaomi S40C
        s40c_amz = extrair_amazon(page, "https://www.amazon.com.br/dp/B0F4K1H6X5")
        s40c_kbm = extrair_kabum(
            page,
            "https://www.kabum.com.br/produto/1047128/robo-aspirador-xiaomi-robot-vacuum-s40c-e101-520-ml-com-30-watts-bivolt-branco",
        )
        s40c_zoom = extrair_zoom(page, "https://www.zoom.com.br/aspirador-po-agua/robo-aspirador-xiaomi-s40c-robot-5000pa-mop-smart")
        cand_s40c = []
        if s40c_amz.get("preco"):
            cand_s40c.append((s40c_amz["preco"], f"Amazon ({s40c_amz.get('vendedor') or 'n/d'})"))
        if s40c_kbm.get("preco_pix"):
            cand_s40c.append((s40c_kbm["preco_pix"], f"KaBuM ({s40c_kbm.get('vendedor') or 'n/d'})"))
        if s40c_zoom.get("menor_preco"):
            cand_s40c.append((s40c_zoom["menor_preco"], f"Zoom/{s40c_zoom.get('loja') or 'loja'}"))
        melhor_s40c = min(cand_s40c, key=lambda x: x[0]) if cand_s40c else (None, "indisponivel")
        dados["modelos"]["xiaomi_s40c"] = {
            "nome": "Xiaomi S40C",
            "amazon": s40c_amz,
            "kabum": s40c_kbm,
            "zoom": s40c_zoom,
            "melhor_preco": melhor_s40c[0],
            "melhor_onde": melhor_s40c[1],
        }

        # 5. Xiaomi S40 Pro (Paraguai)
        s40p_cp = extrair_compras_paraguai(page, CP_S40_PRO_URL)
        melhor_cp = s40p_cp.get("menor_novo") or s40p_cp.get("menor_geral")
        if melhor_cp:
            onde_cp = f"Compras PY/{melhor_cp['loja']} ({fmt_usd(melhor_cp.get('preco_usd'))})"
            if melhor_cp.get("avaria_ou_recond"):
                onde_cp += " [recond.]"
            preco_cp = melhor_cp.get("preco_brl")
        else:
            onde_cp = "indisponivel"
            preco_cp = None
        dados["modelos"]["xiaomi_s40_pro_py"] = {
            "nome": "Xiaomi S40 Pro (Paraguai)",
            "compras_paraguai": s40p_cp,
            "melhor_preco": preco_cp,
            "melhor_onde": onde_cp,
        }

        # 6. Xiaomi S40 Pro (Brasil)
        s40p_amz = extrair_amazon(page, "https://www.amazon.com.br/dp/B0FD9CXF2W")
        s40p_kbm = extrair_kabum(
            page,
            "https://www.kabum.com.br/produto/1069144/robo-de-limpeza-xiaomi-robot-vacuum-s40-pro-bivolt",
        )
        s40p_ml = extrair_ml_vitrine_s40_pro(page)
        s40p_prom = [
            pr
            for pr in extrair_promobit(page, "xiaomi+s40+pro", r"s40\s*pro")
            if not re.search(r"s40c|10\.?000\s*pa", pr.get("texto") or "", re.I)
        ]
        cand_s40p_br: list[tuple[float, str]] = []
        if s40p_ml.get("preco"):
            cand_s40p_br.append((s40p_ml["preco"], "Mercado Livre (Pix)"))
        if s40p_amz.get("preco"):
            frete_s40p = parse_brl(s40p_amz.get("frete") or "") or 0.0
            cand_s40p_br.append(
                (
                    round(s40p_amz["preco"] + frete_s40p, 2),
                    f"Amazon ({s40p_amz.get('vendedor') or 'n/d'} + frete {s40p_amz.get('frete') or 'n/d'})",
                )
            )
        if s40p_kbm.get("disponivel") and s40p_kbm.get("preco_pix"):
            cand_s40p_br.append((s40p_kbm["preco_pix"], f"KaBuM ({s40p_kbm.get('vendedor') or 'n/d'})"))
        melhor_s40p_br = min(cand_s40p_br, key=lambda x: x[0]) if cand_s40p_br else (None, "indisponivel")
        dados["modelos"]["xiaomi_s40_pro_br"] = {
            "nome": "Xiaomi S40 Pro (Brasil)",
            "amazon": s40p_amz,
            "kabum": s40p_kbm,
            "ml_vitrine": s40p_ml,
            "promobit": s40p_prom,
            "melhor_preco": melhor_s40p_br[0],
            "melhor_onde": melhor_s40p_br[1],
        }

        browser.close()
    return dados


def detectar_alteracoes(atual: dict[str, Any], anterior: dict[str, Any] | None) -> list[str]:
    if not anterior:
        return []
    mudancas: list[str] = []
    ant_mods = anterior.get("modelos", {})
    atu_mods = atual.get("modelos", {})
    for key, mod in atu_mods.items():
        ant = ant_mods.get(key)
        if not ant:
            continue
        p_ant = ant.get("melhor_preco")
        p_atu = mod.get("melhor_preco")
        if p_ant != p_atu and (p_ant is not None or p_atu is not None):
            if p_ant is not None and p_atu is not None:
                diff = p_atu - p_ant
                icone = "🟢 *BAIXOU*" if diff < 0 else "🔴 *SUBIU*"
                mudancas.append(
                    f"{icone} *{mod['nome']}:* {fmt_brl(p_ant)} -> *{fmt_brl(p_atu)}* ({mod['melhor_onde']})"
                )
            else:
                mudancas.append(
                    f"🟡 *{mod['nome']}:* era {fmt_brl(p_ant)}, agora *{fmt_brl(p_atu)}* ({mod['melhor_onde']})"
                )
        if key == "k800_pro_127v":
            cup_ant = (ant.get("kabum_preto") or {}).get("cupom")
            cup_atu = (mod.get("kabum_preto") or {}).get("cupom")
            if cup_ant != cup_atu:
                mudancas.append(f"🏷️ *K800 Pro cupom mudou:* {cup_ant or 'nenhum'} -> *{cup_atu or 'nenhum'}*")
    return mudancas


def periodo_dia() -> str:
    h = dt.datetime.now().hour
    if h < 12:
        return "Manha"
    if h < 18:
        return "Tarde"
    return "Noite"


def proxima_checagem() -> str:
    h = dt.datetime.now().hour
    if h < 8:
        return "08:00"
    if h < 14:
        return "14:00"
    if h < 20:
        return "20:00"
    return "08:00 de amanha"


def carregar_historico_jsonl(hist_path: Path) -> list[dict[str, Any]]:
    """Carrega registros validos de um arquivo historico.jsonl."""
    if not hist_path.exists():
        return []
    registros: list[dict[str, Any]] = []
    for linha in hist_path.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if not linha:
            continue
        try:
            registros.append(json.loads(linha))
        except Exception:
            continue
    # Leituras sabidamente erradas sao corrigidas em memoria (config/radar_correcoes.yaml);
    # o arquivo do historico segue intacto.
    return correcoes.aplicar(registros, hist_path.parent.name)


def calcular_extremos_historico(
    historico: list[dict[str, Any]],
    atual: dict[str, Any],
    key: str,
    baseline_preco: float | None = None,
) -> tuple[float | None, float | None]:
    """Retorna (menor_preco, maior_preco) ja registrados para o item."""
    precos: list[float] = []
    if baseline_preco is not None:
        precos.append(float(baseline_preco))
    for reg in historico:
        p = ((reg.get("modelos") or {}).get(key) or {}).get("melhor_preco")
        if p is not None:
            precos.append(float(p))
    p_atual = ((atual.get("modelos") or {}).get(key) or {}).get("melhor_preco")
    if p_atual is not None:
        precos.append(float(p_atual))
    if not precos:
        return None, None
    return min(precos), max(precos)


def formatar_comparacao_extremos(
    preco_atual: float | None,
    menor: float | None,
    maior: float | None,
) -> str:
    """Formata a comparacao do preco atual com o menor e o maior ja registrados."""
    if menor is None or maior is None:
        return "Hist.: sem registros"
    base_txt = f"Hist.: menor *{fmt_brl(menor)}* · maior *{fmt_brl(maior)}*"
    if preco_atual is None:
        return base_txt
    if abs(maior - menor) < 0.01:
        return f"{base_txt} (estavel)"
    diff_min = preco_atual - menor
    diff_max = maior - preco_atual
    parte_min = "no menor preco" if diff_min < 0.01 else f"+{fmt_brl(diff_min)} vs menor"
    parte_max = "no maior preco" if diff_max < 0.01 else f"-{fmt_brl(diff_max)} vs maior"
    return f"{base_txt} ({parte_min} | {parte_max})"


def montar_mensagem(
    atual: dict[str, Any],
    anterior: dict[str, Any] | None,
    primeira_vez: bool = False,
    historico: list[dict[str, Any]] | None = None,
) -> str:
    agora_fmt = dt.datetime.strptime(atual["coletado_em"], "%Y-%m-%d %H:%M").strftime("%d/%m %H:%M")
    mudancas = detectar_alteracoes(atual, anterior)
    hist = historico if historico is not None else carregar_historico_jsonl(HIST_PATH)

    linhas = [f"🤖 *RASTREIO ROBOS • {periodo_dia().upper()} ({agora_fmt})*", ""]

    if anterior is None:
        linhas.append("📌 *Primeira checagem* (base 14/11)")
    elif not mudancas:
        ant_fmt = dt.datetime.strptime(anterior["coletado_em"], "%Y-%m-%d %H:%M").strftime("%d/%m %H:%M")
        linhas.append(f"✅ *Sem alteracoes* desde {ant_fmt}")
    else:
        ant_fmt = dt.datetime.strptime(anterior["coletado_em"], "%Y-%m-%d %H:%M").strftime("%d/%m %H:%M")
        linhas.append(f"🚨 *ALTEROU DESDE {ant_fmt}:*")
        linhas.extend(mudancas)

    ordem = [
        ("dreame_f10", "🥇"),
        ("k800_pro_127v", "🥈"),
        ("tapo_rv20_max", "🥉"),
        ("xiaomi_s40c", "4️⃣"),
        ("xiaomi_s40_pro_py", "5️⃣"),
        ("xiaomi_s40_pro_br", "6️⃣"),
    ]
    resumo_itens: list[tuple[float, str, float | None, float | None, float | None]] = []
    for key, medalha in ordem:
        mod = atual.get("modelos", {}).get(key)
        if not mod:
            continue
        base_info = BASELINE_14_11[key]
        base = base_info["preco"]
        ref_label = base_info.get("ref_label", "14/11")
        p = mod.get("melhor_preco")
        onde = mod.get("melhor_onde")
        menor, maior = calcular_extremos_historico(hist, atual, key, baseline_preco=base)
        comp_extremos = formatar_comparacao_extremos(p, menor, maior)
        resumo_itens.append((p if p is not None else 999999.0, mod["nome"], p, menor, maior))

        if p is None:
            bola = "⚪"
            comp = f"ref {ref_label} {fmt_brl(base)}"
        else:
            diff_base = p - base
            if abs(diff_base) < 0.50:
                bola = "🟢"
                comp = f"igual a {ref_label}"
            elif diff_base < 0:
                bola = "🟢"
                comp = f"*{fmt_brl(abs(diff_base))} mais barato* que {ref_label} (era {fmt_brl(base)})"
            else:
                bola = "🔴"
                comp = f"+{fmt_brl(diff_base)} vs {ref_label} (era {fmt_brl(base)})"

        linhas.append("")
        linhas.append(f"{medalha} *{mod['nome']}*")
        linhas.append(f"{bola} *{fmt_brl(p)}* · {onde}")
        linhas.append(f"📊 {comp}")
        linhas.append(f"📈 {comp_extremos}")

        if key == "dreame_f10":
            proms = [pr for pr in mod.get("promobit", []) if pr.get("preco")]
            if proms:
                p0 = proms[0]
                linhas.append(f"🔥 Alerta Promobit: *{fmt_brl(p0['preco'])}* (checar se ativo)")
        elif key == "k800_pro_127v":
            cup = (mod.get("kabum_preto") or {}).get("cupom")
            if cup == "CASATECH10" and p:
                linhas.append(f"🏷️ Cupom *{cup}* (10%): *~{fmt_brl(p * 0.90)}*")
        elif key == "tapo_rv20_max":
            cupons = (mod.get("amazon") or {}).get("cupons") or []
            if cupons:
                linhas.append(f"🏷️ Cupons na pagina: *{' · '.join(cupons[:3])}*")
        elif key == "xiaomi_s40_pro_py":
            cp = mod.get("compras_paraguai") or {}
            detalhes_cp: list[str] = []
            if cp.get("dolar_hoje"):
                detalhes_cp.append(f"Dolar CP: {fmt_brl(cp['dolar_hoje'])}")
            if cp.get("qtd_ofertas"):
                detalhes_cp.append(f"{cp['qtd_ofertas']} ofertas")
            mg = cp.get("menor_grandes")
            if mg and mg.get("preco_brl") and mg.get("preco_brl") != p:
                detalhes_cp.append(
                    f"Grandes CDE: *{fmt_brl(mg['preco_brl'])}* ({mg['loja']} · {fmt_usd(mg.get('preco_usd'))})"
                )
            mger = cp.get("menor_geral")
            if mger and mger.get("avaria_ou_recond") and mger.get("preco_brl") and (p is None or mger["preco_brl"] < p):
                detalhes_cp.append(
                    f"Recond.: {fmt_brl(mger['preco_brl'])} ({mger['loja']} · {fmt_usd(mger.get('preco_usd'))})"
                )
            if detalhes_cp:
                linhas.append("💱 " + " · ".join(detalhes_cp))
        elif key == "xiaomi_s40_pro_br":
            outras: list[str] = []
            amz = mod.get("amazon") or {}
            ml = mod.get("ml_vitrine") or {}
            if amz.get("preco") and "Amazon" not in (onde or ""):
                outras.append(f"Amazon: {fmt_brl(amz['preco'])} ({amz.get('vendedor') or 'n/d'})")
            elif ml.get("preco") and "Mercado Livre" not in (onde or ""):
                outras.append(f"Mercado Livre: {fmt_brl(ml['preco'])}")
            if outras:
                linhas.append("🏪 Outras lojas: " + " | ".join(outras))
            proms = [pr for pr in mod.get("promobit", []) if pr.get("preco")]
            if proms:
                p0 = proms[0]
                linhas.append(f"🔥 Alerta Promobit: *{fmt_brl(p0['preco'])}* (checar se ativo)")

    linhas.append("")
    linhas.append("🏆 *RESUMO (MENOR / MAIOR HISTORICO)*")
    for _, nome, p, menor, maior in sorted(resumo_itens, key=lambda item: item[0]):
        linhas.append(f"• *{nome}:* *{fmt_brl(p)}* | {formatar_comparacao_extremos(p, menor, maior)}")

    linhas.append("")
    linhas.append(f"⏰ Proxima checagem: *{proxima_checagem()}*")

    if primeira_vez:
        linhas.append("")
        linhas.append("💡 *Pre-Black Friday (27/11):* vale esperar pelos 3 que subiram ou tem cupom (Dreame F10, K800 Pro 127V e S40C). So o Tapo RV20 Max ja esta no piso de 40 dias.")

    return "\n".join(linhas)


# ============================================================================ envio seguro ao chat proprio (S02 / S02-R1)
# Regras (radar/envio.py tem o contrato completo):
# - destino pela IDENTIDADE: a conta logada tem de ser a conta esperada (config privada) e o chat tem de ter o id da propria
#   conta (telefone@c.us ou lid). Titulo exibido, fim do numero e texto parecido nunca escolhem a conversa;
# - S02-R1: o envio e um disparo da wa-js amarrado ao id exato do chat (`sendTextMessage(id, texto, {createChat: false,
#   messageId})`), o mesmo metodo do zapd do skills-pessoais. Nao ha teclado, foco, caixa de texto, selecao nem limpeza:
#   trocar de conversa, rascunho alheio ou edicao na caixa nao mudam o destino nem o conteudo. A busca nao e tocada;
# - a conferencia (conta, id do chat dentro da identidade, chat existente, id da mensagem) roda na pagina, no mesmo trecho
#   sem `await` que dispara: nada na pagina intercala entre conferir e disparar;
# - antes do disparo o diario grava `tentativa` com o sufixo aleatorio do id da mensagem, o hash do destino e o hash do
#   texto; sucesso so com ESSA mensagem, no chat certo, com o texto certo, aceita pelo servico (ack >= 1);
# - depois do disparo qualquer duvida vira [incerto] e nada repete; nova chamada com a mesma chave so le o canal;
# - posse da aba obrigatoria (auxiliar ausente, recusa, tempo esgotado ou retorno invalido = nao toca na aba) e liberada
#   so por quem a pegou; erro ao liberar nunca muda o resultado da entrega;
# - S02-R2: so a origem https://web.whatsapp.com e usada e a sessao tem de estar autenticada no disparo e na leitura; o id da
#   mensagem aceita o sufixo `_out` e tem de voltar igual no disparo e na leitura; resposta fora do contrato fica [incerto];
#   toda chamada bloqueante recebe o saldo do prazo, e o prazo e conferido de novo no ponto do disparo;
# - S02-R4: antes de todo disparo NOVO o canal le as mensagens recentes do chat proprio (decisao do Josemar): se o conteudo
#   desta entrega ja esta la, nao dispara (confirma por essa mensagem, se nenhuma outra entrega a reivindica; senao descarta
#   como duplicado). Leitura indisponivel = nada enviado. Confirmacao antiga incompativel com o destino ao vivo vira
#   `contestado` no diario, e so uma leitura ao vivo compativel a devolve a confirmada;
# - S02-R5: a leitura previa olha TODOS os chats proprios da conta (c.us e lid) e falha (nada enviado) quando a funcao de
#   leitura falta ou responde fora do contrato; revalidacao ao vivo grava a conta conferida (registro antigo sem conta deixa de
#   prender a fila). Limite: entre a leitura previa e o disparo outro aparelho pode entregar o mesmo conteudo (a trava e a
#   posse cobrem so esta maquina);
# - os motivos nunca levam telefone, lid, titulo, nome, trecho da mensagem nem a saida do auxiliar de posse.
WAJS_PATH = Path(r"C:\projetos\skills-pessoais\sec-relatorio-whatsapp\vendor\wppconnect-wa.js")
ESPERA_CONFIRMACAO_S = 20.0
ESPERA_POSSE_S = 300.0
TIMEOUT_ZAP_VIVO_S = 90.0
FOLGA_MINIMA_S = envio.FOLGA_MINIMA_S   # com menos que isso de prazo, nem comeca (nada e disparado)
LIMITE_JS_S = 30.0            # teto de cada operacao assincrona na pagina, mesmo sem prazo
ACK_NOME = {-1: "erro no servico", 0: "pendente no aparelho", 1: "aceito pelo servico", 2: "entregue", 3: "lido", 4: "reproduzido"}
_RECUSA_PONTE = {"origem": (envio.SESSAO, "aba saiu do WhatsApp Web antes do disparo"),
                 "conta": (envio.DESTINO_AMBIGUO, "conta logada mudou antes do disparo"),
                 "fora_da_identidade": (envio.DESTINO_AMBIGUO, "destino fora da identidade da conta"),
                 "chat_ausente": (envio.DESTINO_AUSENTE, "chat proprio sumiu antes do disparo"),
                 "id_invalido": (envio.ANTES_ENTER, "id da mensagem nao corresponde ao chat proprio"),
                 "id_ja_usado": (envio.ANTES_ENTER, "id da mensagem ja existe no chat"),
                 "nao_pronta": (envio.SESSAO, "wa-js deixou de estar pronta antes do disparo"),
                 "nao_autenticada": (envio.SESSAO, "sessao sem autenticacao no disparo"),
                 "prazo": (envio.TEMPO, "prazo do ciclo esgotado no ponto do disparo")}
_RE_SUFIXO = re.compile(r"[A-Za-z0-9]{6,64}(_out)?")   # `_out`: chave do chat consigo mesmo (wa-js cria com selfDir 'out')

JS_PORTA = r"""async (a) => {
  const W = window.WPP;
  const ORIGEM = 'https://web.whatsapp.com';
  // Texto seguro de um identificador: string, `_serialized` ou toString() que devolva string de verdade.
  const ser = x => { if (x === null || x === undefined) return null; if (typeof x === 'string') return x;
      if (typeof x._serialized === 'string') return x._serialized;
      if (typeof x.toString === 'function') { const t = x.toString(); if (typeof t === 'string' && !t.startsWith('[object')) return t; }
      return null; };
  const origemOk = () => { try { return !!window.location && window.location.origin === ORIGEM; } catch (e) { return false; } };
  const pronto = () => !!(W && W.isReady === true && W.conn && typeof W.conn.isMainReady === 'function' && W.conn.isMainReady() === true);
  const autenticado = () => !!W.conn.isAuthenticated && W.conn.isAuthenticated() === true;
  // Conta no formato exato <digitos>[:dispositivo]@c.us; qualquer outra forma nao e uma conta.
  const conta = () => { const w = ser(W.conn.getMyUserId && W.conn.getMyUserId()); return typeof w === 'string' && /^\d{10,15}(:\d{1,4})?@c\.us$/.test(w) ? w : null; };
  const lid = () => { const w = ser(W.conn.getMyUserLid && W.conn.getMyUserLid()); return typeof w === 'string' && /^\d{1,20}@lid$/.test(w) ? w : null; };
  const digitos = w => (w ? w.split('@')[0].split(':')[0] : '');
  const proprios = () => { const d = digitos(conta()); const l = lid(); return [d ? d + '@c.us' : null, l].filter(Boolean); };
  // Origem, prontidao, autenticacao e a MESMA conta, conferidas de novo depois de cada espera.
  const guarda = () => { if (!origemOk()) throw new Error('origem da pagina mudou');
      if (!pronto()) throw new Error('wa-js nao pronta'); if (!autenticado()) throw new Error('sessao sem autenticacao');
      if (!a.conta || digitos(conta()) !== a.conta) throw new Error('conta logada difere da esperada'); };
  const limite = p => { let t; return Promise.race([Promise.resolve(p),
      new Promise((_, no) => { t = setTimeout(() => no(new Error('limite da pagina')), a.limite_ms || 30000); })]).finally(() => clearTimeout(t)); };
  // id da mensagem no chat `alvo`: true_<alvo>_<token>, com o sufixo `_out` opcional; nada de participante nem `_in`
  const idProprio = (id, alvo) => { const pre = 'true_' + alvo + '_';
      return typeof id === 'string' && id.startsWith(pre) && /^[A-Za-z0-9]{6,64}(_out)?$/.test(id.slice(pre.length)); };
  // Sem MsgKey.fromString nao ha como provar que o id e o que a pagina reconhece: nao dispara.
  const idaEVolta = (id, alvo) => { const K = W.whatsapp && W.whatsapp.MsgKey; if (!K || typeof K.fromString !== 'function') return false;
      try { const k = K.fromString(id); return !!k && String(k.toString()) === id && k.fromMe === true && ser(k.remote) === alvo; }
      catch (e) { return false; } };
  if (a.op === 'estado') {
    if (!origemOk() || !pronto()) return {pronto: false};
    return {pronto: true, autenticado: autenticado(), conta: conta(), lid: lid()};
  }
  if (a.op === 'enviar') {
    // Conferencia e disparo no mesmo trecho sincrono (sem await entre eles): nada na pagina roda no meio.
    if (!origemOk()) return {enviado: false, motivo: 'origem'};
    if (!pronto()) return {enviado: false, motivo: 'nao_pronta'};
    if (!autenticado()) return {enviado: false, motivo: 'nao_autenticada'};
    if (!a.conta || digitos(conta()) !== a.conta) return {enviado: false, motivo: 'conta'};
    if (!proprios().includes(a.id)) return {enviado: false, motivo: 'fora_da_identidade'};
    const chat = W.whatsapp.ChatStore.get(a.id);
    if (!chat || ser(chat.id) !== a.id) return {enviado: false, motivo: 'chat_ausente'};
    if (!idProprio(a.msg_id, a.id) || !idaEVolta(a.msg_id, a.id)) return {enviado: false, motivo: 'id_invalido'};
    if (W.whatsapp.MsgStore.get(a.msg_id)) return {enviado: false, motivo: 'id_ja_usado'};
    // prazo informado (inclusive 0) tem de ser numero e ainda nao vencido; sem prazo (null/undefined) nao ha limite
    if (a.ate_ms !== undefined && a.ate_ms !== null && !(typeof a.ate_ms === 'number' && Number.isFinite(a.ate_ms) && Date.now() <= a.ate_ms))
      return {enviado: false, motivo: 'prazo'};
    // createChat:false NAO e lido pela wa-js 4.8.5 (o chat existe e foi conferido acima); previa de link e leitura ficam desligadas
    const disparo = W.chat.sendTextMessage(a.id, a.texto, {createChat: false, messageId: a.msg_id, waitForAck: false, markIsRead: false,
                                                           linkPreview: false, detectMentioned: false});
    const r = await limite(disparo);  // erro daqui em diante: o envio pode ter saido (o Python trata como incerto)
    guarda();
    return {enviado: true, id: ser(r && r.id)};
  }
  guarda();
  if (a.op === 'chats') {
    return W.whatsapp.ChatStore.getModelsArray().filter(c => a.ids.includes(ser(c.id))).map(c => ({id: ser(c.id), t: c.t || 0}));
  }
  if (a.op === 'gerar_id') {
    if (!proprios().includes(a.id)) return null;
    const novo = ser(await limite(W.chat.generateMessageID(a.id)));
    guarda();
    return novo;
  }
  if (a.op === 'msg') {
    let m = W.whatsapp.MsgStore.get(a.id);
    // so "mensagem nao existe" (msg_not_found da wa-js) vira ausencia; tempo esgotado e qualquer outro erro sobem (incerto)
    if (!m && W.chat.getMessageById) { try { m = await limite(W.chat.getMessageById(a.id)); }
      catch (e) { if (e && e.code === 'msg_not_found') m = null; else throw e; } guarda(); }
    if (!m) return {existe: false};
    return {existe: true, id: ser(m.id), fromMe: !!m.id && m.id.fromMe === true, remote: ser(m.id && m.id.remote),
            ack: (m.ack === undefined ? null : m.ack), body: (m.type === 'chat' ? m.body : '') || ''};
  }
  if (a.op === 'recentes') {
    // mensagens recentes DESTA conta no chat proprio (leitura antes do disparo): so le, nada e marcado como lido
    if (!proprios().includes(a.id)) return null;
    const chat = W.whatsapp.ChatStore.get(a.id);
    if (!chat || ser(chat.id) !== a.id) return null;
    // S02-R5 (B3): sem a funcao, ou resposta que nao e lista, a leitura FALHOU (nunca vira "chat vazio")
    if (typeof W.chat.getMessages !== 'function') throw new Error('leitura do chat indisponivel');
    const lista = await limite(W.chat.getMessages(a.id, {count: a.n || 50})); guarda();
    if (!Array.isArray(lista)) throw new Error('leitura do chat fora do contrato');
    const locais = chat.msgs && typeof chat.msgs.getModelsArray === 'function' ? chat.msgs.getModelsArray() : [];
    const vistos = new Set(), out = [];
    for (const m of [...lista, ...(Array.isArray(locais) ? locais : [])]) {
      const id = ser(m && m.id);
      if (!id || vistos.has(id)) continue;
      vistos.add(id);
      if (!(m.id.fromMe === true) || ser(m.id.remote) !== a.id || !Number.isFinite(m.t) || m.t < (a.desde || 0)) continue;
      out.push({id: id, t: m.t, ack: (m.ack === undefined ? null : m.ack), body: (m.type === 'chat' ? m.body : '') || ''});
    }
    return out;
  }
  throw new Error('operacao desconhecida');
}"""


def garantir_zap_vivo() -> tuple[bool, str]:
    """Sobe/confere o navegador dedicado. Nunca levanta: tempo esgotado e codigo de saida viram motivo. Respeita o prazo."""
    if not ZAP_VIVO_JS.exists():
        return True, "zap-vivo ausente nesta maquina; segue para a aba ja aberta"
    limite = envio.limitar(TIMEOUT_ZAP_VIVO_S)
    if limite < FOLGA_MINIMA_S:
        return envio.resultado(envio.TEMPO, "prazo do ciclo esgotado antes do zap-vivo; nada foi enviado")
    try:
        proc = subprocess.run(["node", str(ZAP_VIVO_JS), "josemardp"], check=False, timeout=limite,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return envio.resultado(envio.TEMPO, f"zap-vivo nao respondeu em {limite:.0f} s; nada foi enviado")
    except (OSError, subprocess.SubprocessError) as exc:
        return envio.resultado(envio.SESSAO, f"zap-vivo nao executou ({type(exc).__name__}); nada foi enviado")
    if proc.returncode != 0:
        return envio.resultado(envio.SESSAO, f"zap-vivo devolveu codigo {proc.returncode}; nada foi enviado")
    return True, "zap-vivo ok"


def carregar_destino_config() -> str | None:
    """Telefone da conta esperada (so digitos), da config privada: `conta_esperada` ou, por compatibilidade, `chat_title`
    quando ele e um telefone. Nao ha deteccao pela conta logada: ela precisa BATER com esta, nao substitui-la."""
    return envio.ler_conta_esperada(CONFIG_PATH)


def _digitos_conta(wid: str | None) -> str:
    """'5500900000000:12@c.us' -> '5500900000000'. Lid nao vira telefone."""
    m = re.fullmatch(r"(\d{10,15})(?::\d{1,4})?@c\.us", wid) if isinstance(wid, str) else None
    return m.group(1) if m else ""


class PortaPlaywright:
    """Operacoes na aba ja aberta do WhatsApp Web, todas pela wa-js. Nao usa teclado, mouse, caixa de texto nem busca."""

    def __init__(self, page, conta: str | None = None):
        self.pg = page
        self.conta = conta      # telefone esperado (so digitos): a pagina confere a conta em TODA operacao

    def fixar_conta(self, conta: str | None) -> "PortaPlaywright":
        self.conta = conta
        return self

    def preparar(self, espera_s: float = 20.0) -> bool:
        if not _origem_whatsapp(getattr(self.pg, "url", None)):      # nada roda (nem a wa-js) fora do WhatsApp Web
            return False
        if not self.pg.evaluate("() => !!(window.WPP && window.WPP.isReady !== undefined)"):
            if not WAJS_PATH.exists():
                return False
            cdp = self.pg.context.new_cdp_session(self.pg)
            try:
                r = cdp.send("Runtime.evaluate", {"expression": WAJS_PATH.read_text(encoding="utf-8"), "timeout": _limite_ms()})
                if r.get("exceptionDetails"):
                    return False
            finally:
                cdp.detach()
        limite = time.monotonic() + espera_s
        while True:
            if (self.estado() or {}).get("pronto"):
                return True
            if time.monotonic() >= limite:
                return False
            time.sleep(0.5)

    def _js(self, op: str, **kw):
        if not _origem_whatsapp(getattr(self.pg, "url", None)):       # a aba saiu do WhatsApp Web depois de selecionada
            raise RuntimeError("origem da pagina mudou")
        if op != "estado":
            kw.setdefault("conta", self.conta)
        return self.pg.evaluate(JS_PORTA, {"op": op, **kw})

    def estado(self) -> dict:
        return self._js("estado") or {}

    def chats_proprios(self, ids: list[str]) -> list[dict]:
        return self._js("chats", ids=list(ids)) or []

    def gerar_id(self, chat_id: str) -> str | None:
        return self._js("gerar_id", id=chat_id, limite_ms=_limite_ms())

    def enviar(self, chat_id: str, texto: str, msg_id: str, conta: str, ate_ms: int | None = None) -> Any:
        """Devolve a resposta CRUA da pagina: quem classifica e `_classificar_disparo` (nulo nao vira recusa)."""
        return self._js("enviar", id=chat_id, texto=texto, msg_id=msg_id, conta=conta, ate_ms=ate_ms, limite_ms=_limite_ms())

    def msg(self, msg_id: str) -> dict:
        return self._js("msg", id=msg_id, limite_ms=_limite_ms()) or {}

    def recentes(self, chat_id: str, desde: int, n: int) -> Any:
        """Mensagens desta conta no chat proprio desde `desde` (epoch s). Resposta crua: quem valida e `_ja_no_chat`."""
        return self._js("recentes", id=chat_id, desde=desde, n=n, limite_ms=_limite_ms())


def _limite_ms() -> int:
    """Teto de uma operacao assincrona na pagina: o saldo do prazo (minimo 1 s, para ler o que acabou de sair)."""
    return int(max(1.0, envio.limitar(LIMITE_JS_S)) * 1000)


def _sem_tempo() -> bool:
    resta = envio.restante()
    return resta is not None and resta < FOLGA_MINIMA_S


def _ids_proprios(st: dict) -> list[str]:
    ids = []
    dig = _digitos_conta(st.get("conta"))
    if dig:
        ids.append(f"{dig}@c.us")
    lid = st.get("lid")
    if isinstance(lid, str) and re.fullmatch(r"\d{1,20}@lid", lid):
        ids.append(lid)
    return ids


def _sufixo(msg_id: Any, alvo: str) -> str | None:
    """'true_<alvo>_<token>[_out]' -> '<token>[_out]'. Outro chat, outra direcao ou participante: None."""
    pre = f"true_{alvo}_"
    if not isinstance(msg_id, str) or not msg_id.startswith(pre):
        return None
    suf = msg_id[len(pre):]
    return suf if _RE_SUFIXO.fullmatch(suf) else None


def _classe_id(msg_id: Any, alvo: str) -> str:
    """Por que o id foi recusado, sem expor o id: so a classe."""
    if msg_id is None or msg_id == "":
        return "vazio"
    if not isinstance(msg_id, str):
        return "tipo_inesperado"
    if not msg_id.startswith("true_"):
        return "direcao"
    if not msg_id.startswith(f"true_{alvo}_"):
        return "chat_divergente"
    return "participante" if "@" in msg_id[len(f"true_{alvo}_"):] else "formato_do_token"


def _avaliar(m: dict, msg_id: str, alvo: str, h: str) -> tuple[str, int | None]:
    """A mensagem com o id desta tentativa: ('confirmada'|'erro_servico'|'pendente'|'diferente'|'nada', ack)."""
    if not isinstance(m, dict) or m.get("existe") is not True:
        return "nada", None
    if m.get("id") != msg_id or m.get("fromMe") is not True or m.get("remote") != alvo or envio.hash_texto(m.get("body") or "") != h:
        return "diferente", None
    ack = m.get("ack")
    if isinstance(ack, int) and not isinstance(ack, bool) and ack >= 1:
        return "confirmada", ack
    if isinstance(ack, int) and not isinstance(ack, bool) and ack < 0:
        return "erro_servico", ack
    return "pendente", ack


def _classificar_disparo(r: Any, msg_id: str) -> tuple[str, str | None]:
    """('disparado'|'recusado'|'indefinido', motivo). Depois do registro, so a recusa EXATA e conhecida libera nova tentativa."""
    if isinstance(r, dict):
        if set(r) == {"enviado", "id"} and r["enviado"] is True and r["id"] == msg_id:
            return "disparado", None
        if set(r) == {"enviado", "motivo"} and r["enviado"] is False and isinstance(r["motivo"], str) and r["motivo"] in _RECUSA_PONTE:
            return "recusado", r["motivo"]
    return "indefinido", None


def _ja_no_chat(porta, alvo: str, chave_envio: str, h: str, ent_h: str, conta_h: str) -> tuple[bool, str, bool] | None:
    """Leitura do chat proprio antes de um disparo novo (S02-R4, decisao do Josemar). O conteudo desta entrega ja esta la?
    - mensagem desta conta com o mesmo conteudo (inteiro ou depois do rotulo de reenvio), nao reivindicada por outra entrega:
      vira a prova desta entrega (confirmada com aceite, sem aceite fica incerta) e nada e disparado;
    - o mesmo conteudo ja reivindicado por outra entrega (ou com id fora do formato), com aceite do servico: `[duplicado]`,
      nada e disparado (perder o aviso repetido); sem aceite: `[incerto]`, nada e disparado e nada e descartado (S02-R6, C4);
    - mensagem com erro no servico (`ack` negativo) nao saiu: e ignorada;
    - leitura fora do contrato ou indisponivel: nada e disparado (sessao), pode tentar de novo.
    None: nada igual no chat, segue para o disparo."""
    desde = int(time.time() - envio.LEITURA_PREVIA_S)
    lista = porta.recentes(alvo, desde, envio.LEITURA_PREVIA_N)
    if not isinstance(lista, list):
        return (*envio.resultado(envio.SESSAO, "leitura do chat proprio antes do disparo indisponivel; nada foi enviado"), True)
    alvo_h = envio.hash_id(alvo)
    for m in reversed(lista):
        if not isinstance(m, dict) or not isinstance(m.get("body"), str) or not ({h, ent_h} & envio.hashes_de_corpo(m["body"])):
            continue
        ack = m.get("ack")
        if isinstance(ack, int) and not isinstance(ack, bool) and ack < 0:
            continue                      # S02-R6 (C4): erro no servico, a mensagem nao saiu; nao e prova de nada
        aceita = isinstance(ack, int) and not isinstance(ack, bool) and ack >= 1
        suf = _sufixo(m.get("id"), alvo)
        if not suf or envio.msg_reivindicada(chave_envio, suf, alvo_h):
            if aceita:
                return (*envio.resultado(envio.DUPLICADO, "o mesmo conteudo ja esta no chat proprio por outra entrega; nada foi enviado"), False)
            # S02-R6 (C4): sem aceite do servico nao da para dizer que o conteudo saiu; nao descarta, espera a conferencia
            return (*envio.resultado(envio.INCERTO, "o mesmo conteudo esta no chat proprio sem aceite do servico e nao e desta "
                                                    "entrega; nada foi enviado, conferir"), False)
        ref = {"msg": suf, "alvo_h": alvo_h, "hash_texto": envio.hash_texto(m["body"]), "ent_h": ent_h, "conta_h": conta_h}
        try:
            envio.marcar(chave_envio, "confirmado" if aceita else "incerto", via="leitura_previa", ack=ack, **ref)
        except OSError:
            return (*envio.resultado(envio.ANTES_ENTER, "diario de envio indisponivel; nada foi enviado"), False)
        if aceita:
            return (*envio.resultado(envio.CONFIRMADO, f"o conteudo desta entrega ja estava no chat proprio ({ACK_NOME.get(ack, ack)}); "
                                                       "nada reenviado"), False)
        return (*envio.resultado(envio.INCERTO, "o conteudo desta entrega esta no chat sem aceite do servico; nao repito sem reconciliar"), False)
    return None


def _reconciliar(porta, chave_envio: str, ant: dict, ids: list[str], conta_h: str | None = None) -> tuple[str, str]:
    """Le o canal para uma tentativa sem desfecho. Nunca dispara. Devolve ('confirmado'|'incerto', motivo).
    So grava se a tentativa pendente continua sendo EXATAMENTE a que foi lida (referencia completa)."""
    ref = {k: ant.get(k) for k in envio.REF_CAMPOS}
    lida = ant.get("msg")
    mudou = ("incerto", "a tentativa mudou durante a leitura; nada gravado nem reenviado")
    if ant.get("conflito"):
        return "incerto", "registros do diario divergem entre si; nada gravado nem reenviado, conferir"
    if conta_h and ant.get("conta_h") and ant["conta_h"] != conta_h:
        return "incerto", "tentativa de outra conta; nada gravado nem reenviado, conferir"
    alvo = next((cid for cid in ids if envio.hash_id(cid) == ant.get("alvo_h")), None)
    if not lida or not alvo or not ant.get("hash_texto"):
        if not alvo and ant.get("alvo_h"):
            return "incerto", "destino da tentativa anterior nao e mais desta conta; nada gravado nem reenviado, conferir"
        envio.marcar_se_pendente(chave_envio, ant, "incerto", motivo="sem referencia verificavel da mensagem", **ref)
        return "incerto", "tentativa anterior sem referencia verificavel; nada reenviado"
    msg_id = f"true_{alvo}_{lida}"
    achado, ack = _avaliar(porta.msg(msg_id), msg_id, alvo, ant["hash_texto"])
    if achado == "confirmada" and envio.msg_reivindicada(chave_envio, lida, ant.get("alvo_h")):
        achado = "reivindicada"     # a mesma mensagem do chat ja e a prova de OUTRA entrega: uma prova nao confirma duas
    if achado == "confirmada":
        if conta_h:
            ref["conta_h"] = conta_h        # a conta logada foi conferida agora: a prova passa a carregar a conta
        if not envio.marcar_se_pendente(chave_envio, ant, "confirmado", via="reconciliacao", ack=ack, **ref):
            return mudou
        return "confirmado", f"reconciliado: a mensagem desta tentativa esta no chat proprio ({ACK_NOME.get(ack, ack)}); nada reenviado"
    if not envio.marcar_se_pendente(chave_envio, ant, "incerto", motivo=f"reconciliacao: {achado}", **ref):
        return mudou
    return "incerto", f"tentativa anterior sem confirmacao (leitura: {achado}); nada reenviado"


def _enviar_na_porta(porta, esperado: str | None, mensagem: str, chave_envio: str,
                     espera_confirmacao_s: float | None = None) -> tuple[bool, str, bool]:
    """Uma tentativa completa. Devolve (ok, info, pode_repetir). Nunca levanta."""
    espera_confirmacao_s = ESPERA_CONFIRMACAO_S if espera_confirmacao_s is None else espera_confirmacao_s
    h = envio.hash_texto(mensagem)
    ent_h = envio.entrega_h(mensagem)
    registrou = False
    ref: dict = {}

    def sem_tempo():
        return (*envio.resultado(envio.TEMPO, "prazo do ciclo esgotado antes do disparo; nada foi enviado"), True)

    try:
        if not esperado:
            return (*envio.resultado(envio.DESTINO_AUSENTE, "conta esperada nao configurada; nada foi enviado"), False)
        fixar = getattr(porta, "fixar_conta", None)
        if callable(fixar):
            fixar(esperado)
        st = porta.estado()
        if st.get("pronto") is not True or st.get("autenticado") is not True:
            return (*envio.resultado(envio.SESSAO, "WhatsApp Web sem sessao autenticada e pronta; nada foi enviado"), True)
        if _digitos_conta(st.get("conta")) != esperado:
            return (*envio.resultado(envio.DESTINO_AMBIGUO, "conta logada difere da conta esperada; nada foi enviado"), False)
        ids = _ids_proprios(st)
        conta_h = envio.hash_id(esperado)

        # S02-R8: ja com a trava do envio, reorganiza a entrega (chaves equivalentes e situacao da fila) antes de ler o diario
        bloqueio = envio.conferir()
        if bloqueio:
            return (*bloqueio, False)

        # Tentativa anterior da mesma entrega: nunca disparar de novo sem desfecho; so ler o canal.
        try:
            ant = envio.situacao(chave_envio)
        except envio.DiarioIlegivel:
            return (*envio.resultado(envio.ANTES_ENTER, "diario de envio ilegivel; nada enviado ate conferir"), False)
        lido = None
        if ant and ant.get("estado") in envio.PENDENTE:
            res, lido = _reconciliar(porta, chave_envio, ant, ids, conta_h)
            if res != "confirmado":
                return (*envio.resultado(envio.INCERTO, lido), False)
            ant = {**ant, "estado": "confirmado", "conta_h": ant.get("conta_h") or conta_h}
        if ant and ant.get("estado") in envio.CONFIRMADOS | {envio.CONTESTADO} and envio.mesma_entrega(ant, chave_envio, ent_h, h):
            # Confirmacao antiga so vale com prova compativel de conta E destino ao vivo; sem ela fica incerta (bloqueada), nunca
            # reaproveitada e nunca repetida: o historico e preservado, mas nao homologa a conta ou o destino de agora.
            # S02-R4 (A2): a incompatibilidade vista ao vivo fica no diario (`contestado`, com a conta vista), para nenhuma rota
            # offline promover a entrega; uma leitura ao vivo compativel (lid de volta) a devolve a confirmada.
            refs_ant = {k: ant[k] for k in envio.REF_CAMPOS if ant.get(k) is not None}
            if not envio.prova_compativel(ant, conta_h, {envio.hash_id(i) for i in ids}):
                if ant.get("estado") != envio.CONTESTADO or ant.get("visto_conta_h") != conta_h:
                    try:
                        envio.marcar(chave_envio, envio.CONTESTADO, motivo="prova_incompativel_ao_vivo", visto_conta_h=conta_h, **refs_ant)
                    except OSError:
                        pass
                return (*envio.resultado(envio.INCERTO, "confirmacao anterior sem prova compativel com a conta e o destino atuais; "
                                                        "nada reenviado, conferir"), False)
            if ant.get("estado") == envio.CONTESTADO or not ant.get("conta_h"):
                # S02-R5 (B5): a conta foi conferida agora; a prova passa a carregar a conta (registro antigo sem `conta_h`)
                try:
                    envio.marcar(chave_envio, "confirmado", via="revalidado_ao_vivo", **{**refs_ant, "conta_h": conta_h})
                except OSError:
                    return (*envio.resultado(envio.INCERTO, "confirmacao revalidada ao vivo sem registro no diario; nada reenviado"), False)
            return (*envio.resultado(envio.CONFIRMADO, lido or "ja confirmado antes esta entrega; nada reenviado"), False)
        # daqui em diante: entrega nova (ou outro conteudo na mesma chave, com a anterior ja resolvida)

        if envio.so_leitura_ativo():
            return (*envio.resultado(envio.ANTES_ENTER, "somente leitura: a tentativa pendente ja nao existe e o item ainda nao foi "
                                                        "revalidado; nada foi enviado"), True)
        if _sem_tempo():
            return sem_tempo()
        candidatos = porta.chats_proprios(ids)
        if not candidatos:
            return (*envio.resultado(envio.DESTINO_AUSENTE, "chat proprio nao encontrado pela identidade da conta; nada foi enviado"), False)
        alvo = max(candidatos, key=lambda c: c.get("t") or 0)["id"]
        if alvo not in ids:
            return (*envio.resultado(envio.DESTINO_AMBIGUO, "candidato fora da identidade da conta; nada foi enviado"), False)
        if _sem_tempo():
            return sem_tempo()
        # S02-R5 (B3): a leitura previa olha TODOS os chats proprios desta conta (c.us e lid), nao so o escolhido para o disparo
        for cid in sorted({c["id"] for c in candidatos if c.get("id") in ids}, key=lambda c: c != alvo):
            previa = _ja_no_chat(porta, cid, chave_envio, h, ent_h, conta_h)
            if previa is not None:
                return previa
        if _sem_tempo():
            return sem_tempo()
        msg_id = porta.gerar_id(alvo)
        suf = _sufixo(msg_id, alvo)
        if not suf:
            motivo = f"id de mensagem invalido para o chat proprio (classe: {_classe_id(msg_id, alvo)}); nada foi enviado"
            return (*envio.resultado(envio.ANTES_ENTER, motivo), True)
        if _sem_tempo():
            return sem_tempo()
        ref = {"msg": suf, "alvo_h": envio.hash_id(alvo), "hash_texto": h, "ent_h": ent_h, "conta_h": conta_h}
        try:
            with envio.exclusao_estado():      # conferir e registrar a tentativa sao um passo so (sem IO externo aqui)
                bloqueio = envio.conferir()
                if bloqueio:
                    return (*bloqueio, False)
                agora_reg = envio.situacao(chave_envio)
                if agora_reg and agora_reg.get("estado") in envio.PENDENTE | envio.CONFIRMADOS | {envio.CONTESTADO} \
                        and envio.mesma_entrega(agora_reg, chave_envio, ent_h, h):
                    return (*envio.resultado(envio.INCERTO, "a entrega ganhou disparo registrado durante o preparo; nada enviado"), False)
                envio.marcar(chave_envio, "tentativa", **ref)
        except (OSError, envio.DiarioIlegivel):
            return (*envio.resultado(envio.ANTES_ENTER, "diario de envio indisponivel; nada foi enviado"), False)
        registrou = True

        if _sem_tempo():        # o registro pode ter demorado: nada saiu, desfaz a tentativa
            envio.marcar(chave_envio, "abortado", motivo="prazo", **ref)
            return sem_tempo()
        resta = envio.restante()
        ate_ms = None if resta is None else int((time.time() + resta - 1.0) * 1000)
        tipo, recusa = _classificar_disparo(porta.enviar(alvo, mensagem, msg_id, esperado, ate_ms), msg_id)
        if tipo == "recusado":
            cod, motivo = _RECUSA_PONTE[recusa]
            envio.marcar(chave_envio, "abortado", motivo=recusa, **ref)
            return (*envio.resultado(cod, motivo + "; nada foi enviado"), cod in (envio.SESSAO,))
        if tipo == "indefinido":
            envio.marcar(chave_envio, "incerto", motivo="resposta_invalida", **ref)
            return (*envio.resultado(envio.INCERTO, "resposta do disparo fora do contrato; nao repito sem reconciliar"), False)

        limite = time.monotonic() + envio.limitar(espera_confirmacao_s)
        achado, ack = "nada", None
        while True:
            achado, ack = _avaliar(porta.msg(msg_id), msg_id, alvo, h)
            if achado == "confirmada" or time.monotonic() >= limite:
                break
            time.sleep(1.0)
        if achado == "confirmada":
            envio.marcar(chave_envio, "confirmado", ack=ack, **ref)
            return (*envio.resultado(envio.CONFIRMADO, f"mensagem desta tentativa no chat proprio ({ACK_NOME.get(ack, ack)})"), False)
        motivo = {"pendente": f"mensagem registrada no chat, sem aceite do servico ({ACK_NOME.get(ack, ack)})",
                  "erro_servico": f"mensagem registrada no chat com erro no servico ({ACK_NOME.get(ack, ack)}); conferir antes de reenviar",
                  "diferente": "a mensagem desta tentativa nao confere com o texto, o id ou o destino",
                  "nada": "disparo sem mensagem visivel no chat"}[achado]
        envio.marcar(chave_envio, "incerto", motivo=achado, **ref)
        return (*envio.resultado(envio.INCERTO, motivo + "; nao repito sem reconciliar"), False)
    except Exception as exc:  # noqa: BLE001
        nome = type(exc).__name__
        if registrou:
            try:
                envio.marcar(chave_envio, "incerto", motivo=f"excecao {nome}", **ref)
            except OSError:
                pass  # a tentativa ja esta registrada como pendente
            return (*envio.resultado(envio.INCERTO, f"excecao depois do registro do disparo ({nome}); nao repito sem reconciliar"), False)
        cod = envio.TEMPO if "timeout" in nome.lower() else envio.SESSAO
        return (*envio.resultado(cod, f"excecao antes do disparo ({nome}); nada foi enviado"), True)


def _origem_whatsapp(url: Any) -> bool:
    """So a origem https exata. Dominio parecido, consulta, usuario na URL ou outra porta nao servem."""
    try:
        u = urlsplit(str(url))
    except ValueError:
        return False
    return u.scheme == "https" and u.netloc.lower() in ("web.whatsapp.com", "web.whatsapp.com:443")


def _conectar_porta(p):
    br = p.chromium.connect_over_cdp(CDP_URL, timeout=max(1000, int(envio.limitar(30.0) * 1000)))
    pg = next((x for c in br.contexts for x in c.pages if _origem_whatsapp(x.url)), None)
    return PortaPlaywright(pg) if pg is not None else None


def _enviar_uma_vez(mensagem: str, chave_envio: str) -> tuple[bool, str, bool]:
    """Uma tentativa pela aba ja aberta na porta 9230 (nunca abre outra aba)."""
    try:
        with sync_playwright() as p:
            porta = _conectar_porta(p)
            if porta is None:
                return (*envio.resultado(envio.SESSAO, "aba do WhatsApp Web nao encontrada na porta 9230; nada foi enviado"), True)
            if not porta.preparar(espera_s=envio.limitar(20.0)):
                if _sem_tempo():
                    return (*envio.resultado(envio.TEMPO, "prazo do ciclo esgotado preparando a wa-js; nada foi enviado"), True)
                return (*envio.resultado(envio.SESSAO, "wa-js indisponivel: identidade nao verificavel; nada foi enviado"), True)
            return _enviar_na_porta(porta, carregar_destino_config(), mensagem, chave_envio, envio.limitar(ESPERA_CONFIRMACAO_S))
    except Exception as exc:  # noqa: BLE001 - CDP caido, aba recarregando etc.
        nome = type(exc).__name__
        st = envio.estado_na_chamada(chave_envio, envio.chamada_atual())
        if st == "confirmado":
            return (*envio.resultado(envio.CONFIRMADO, f"confirmado no diario; erro na conexao depois ({nome}) ignorado"), False)
        if st == "pendente":
            return (*envio.resultado(envio.INCERTO, f"excecao na conexao ({nome}) com disparo registrado"), False)
        return (*envio.resultado(envio.TEMPO if "timeout" in nome.lower() else envio.SESSAO, f"falha na conexao com a aba ({nome}); nada foi enviado"), True)


def _posse_quem() -> str:
    """Identifica ESTA execucao: outra execucao da Central nunca passa por dona da posse nem a solta."""
    return f"central-compras: envio whatsapp [{os.getpid()}-{secrets.token_hex(4)}]"


def _data_hora_possivel(dd: str, mm: str, hh: str, mi: str, ss: str | None) -> bool:
    """Dia, mes e horario da posse existem no calendario (o ano nao vem na linha: vale o corrente, e 29/02 so em bissexto)."""
    try:
        dt.datetime(dt.date.today().year, int(mm), int(dd), int(hh), int(mi), int(ss or 0))
    except ValueError:
        return False
    return True


def _adquirir_posse_zap(quem: str, espera_max_s: float = ESPERA_POSSE_S, intervalo_s: float = 5.0) -> tuple[bool, str]:
    """Adquire a posse compartilhada da aba (zap-posse.py). So devolve True com resposta valida do auxiliar para ESTA
    execucao. Ausencia, recusa, tempo esgotado e retorno invalido devolvem False. O motivo nunca traz a saida do auxiliar."""
    if not ZAP_POSSE_PY.exists():
        return False, "auxiliar de posse ausente; nada feito na aba"
    prazo = time.monotonic() + max(0.0, espera_max_s)
    # linha unica que o zap-posse.py imprime ao conceder, com o titular EXATO desta execucao
    concedida = re.compile(rf"ok: posse do zap josemardp com '{re.escape(quem)}' (at(?:\u00e9|e|\u00c3\u00a9|\ufffd{{1,2}})) "
                           r"(\d{2})/(\d{2}) (\d{2}):(\d{2})(?::(\d{2}))?( \(renove antes\))?")
    while True:
        saldo = envio.limitar(15.0)
        if saldo < 1.0:
            return False, "prazo do ciclo esgotado antes de pegar a posse"
        try:
            proc = subprocess.run(
                [sys.executable, str(ZAP_POSSE_PY), "pegar", "josemardp", "--quem", quem],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=saldo,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except subprocess.TimeoutExpired:
            return False, f"auxiliar de posse nao respondeu em {saldo:.0f} s"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"auxiliar de posse nao executou ({type(exc).__name__})"
        saida = (proc.stdout or "").strip()
        if proc.returncode == 0:
            m = concedida.fullmatch(saida)
            if m and _data_hora_possivel(*m.group(2, 3, 4, 5, 6)):
                return True, "posse adquirida"
            return False, "retorno invalido do auxiliar de posse"
        if proc.returncode != 2:
            return False, f"auxiliar de posse devolveu codigo {proc.returncode}"
        restante = prazo - time.monotonic()
        if restante <= 0:
            return False, "aba com outra sessao (espera esgotada)"
        time.sleep(min(intervalo_s, restante))


def _soltar_posse_zap(quem: str) -> None:
    """Libera a posse que ESTA execucao adquiriu (o auxiliar recusa soltar posse de outro `quem`)."""
    if not ZAP_POSSE_PY.exists():
        return
    try:
        subprocess.run(
            [sys.executable, str(ZAP_POSSE_PY), "soltar", "josemardp", "--quem", quem],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            timeout=max(3.0, envio.limitar(15.0)),   # soltar sempre tenta, mesmo sem saldo
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _aviso_limpeza(onde: str, exc: Exception) -> None:
    print(f"[ZAP] aviso: erro ao liberar {onde} ({type(exc).__name__}); o resultado da entrega nao muda", file=sys.stderr)


def enviar_whatsapp(mensagem: str, tentativas: int = 3) -> tuple[bool, str]:
    """Envia ao chat proprio. Devolve sempre (ok, info) com codigo de radar/envio.py; nunca levanta.
    Trava de envio e posse da aba sao liberadas em toda saida; erro de limpeza nao muda o resultado."""
    with envio.chamada() as marca:
        return _enviar_whatsapp(mensagem, tentativas, marca)


def _enviar_whatsapp(mensagem: str, tentativas: int, marca: str) -> tuple[bool, str]:
    quem = _posse_quem()
    chave_envio = envio.chave_atual(mensagem)
    final: tuple[bool, str] | None = None
    resta = envio.restante()
    if resta is not None and resta < FOLGA_MINIMA_S:
        return envio.resultado(envio.TEMPO, "prazo do ciclo esgotado; nada foi enviado")
    try:
        # Um envio por vez na aba compartilhada: relatorio e alerta urgente nao podem disparar ao mesmo tempo.
        with trava.aguardar("whatsapp-envio", espera_max_s=envio.limitar(ESPERA_POSSE_S)):
            ok_posse, motivo_posse = _adquirir_posse_zap(quem, espera_max_s=envio.limitar(ESPERA_POSSE_S))
            if not ok_posse:
                if _sem_tempo():      # S02-R4 (A6): a espera acabou porque o prazo do ciclo acabou, nao foi tentativa
                    final = envio.resultado(envio.TEMPO, "prazo do ciclo esgotado esperando a posse da aba; nada foi enviado")
                else:
                    final = envio.resultado(envio.POSSE, f"posse da aba indisponivel: {motivo_posse}")
                return final
            try:
                final = _enviar_com_retentativas(mensagem, tentativas, chave_envio)
            finally:
                try:
                    _soltar_posse_zap(quem)
                except Exception as exc:  # noqa: BLE001
                    _aviso_limpeza("a posse da aba", exc)
            return final
    except trava.TravaOcupada:
        if _sem_tempo():
            return envio.resultado(envio.TEMPO, "prazo do ciclo esgotado esperando a trava de envio; nada foi enviado")
        return envio.resultado(envio.POSSE, "WhatsApp ocupado por outro envio alem do prazo de espera")
    except Exception as exc:  # noqa: BLE001 - o canal nunca derruba quem chamou
        if final is not None:
            _aviso_limpeza("a trava de envio", exc)
            return final
        st = envio.estado_na_chamada(chave_envio, marca)
        if st == "confirmado":
            return envio.resultado(envio.CONFIRMADO, f"confirmado no diario; erro inesperado depois ({type(exc).__name__}) ignorado")
        if st == "pendente":
            return envio.resultado(envio.INCERTO, f"erro inesperado ({type(exc).__name__}) depois do disparo registrado")
        return envio.resultado(envio.ANTES_ENTER, f"erro inesperado ({type(exc).__name__}) antes do disparo")


def _enviar_com_retentativas(mensagem: str, tentativas: int, chave_envio: str | None = None) -> tuple[bool, str]:
    """Repete so o que falhou comprovadamente antes do disparo e pode melhorar sozinho (sessao, tempo), dentro do prazo."""
    chave_envio = chave_envio or envio.chave_atual(mensagem)
    ok_vivo, info_vivo = garantir_zap_vivo()
    if not ok_vivo:
        return False, info_vivo
    info = "sem tentativa"
    feitas = 0
    for n in range(1, tentativas + 1):
        if envio.limitar(ESPERA_CONFIRMACAO_S + FOLGA_MINIMA_S) < FOLGA_MINIMA_S:
            if feitas == 0:
                info = envio.resultado(envio.TEMPO, "prazo do ciclo esgotado antes da tentativa; nada foi enviado")[1]
            break
        feitas = n
        ok, info, pode_repetir = _enviar_uma_vez(mensagem, chave_envio)
        if ok:
            return True, info + (f" | tentativa {n}" if n > 1 else "")
        if not pode_repetir or envio.codigo(info) not in envio.ANTES_DO_ENTER:
            break
        if n < tentativas:
            pausa = 8 * n
            if envio.limitar(pausa + ESPERA_CONFIRMACAO_S + FOLGA_MINIMA_S) < pausa + FOLGA_MINIMA_S:
                break
            time.sleep(pausa)
    return False, f"{info} (apos {feitas} tentativa(s))"


def _revalidar_contestado(ant: dict, ids: list[str], conta_h: str) -> tuple[str, str]:
    """Confirmacao contestada ao vivo (ex.: lid trocado): se o destino registrado voltou a ser um chat proprio desta conta, a
    confirmacao volta a valer. So le; nunca dispara."""
    if ant.get("conflito") or not envio.prova_compativel(ant, conta_h, {envio.hash_id(i) for i in ids}):
        return "incerto", "confirmacao continua incompativel com a conta e o destino atuais; nada reenviado, conferir"
    atual = envio.situacao(ant["chave"])
    if not atual or atual.get("estado") != envio.CONTESTADO or any(atual.get(k) != ant.get(k) for k in envio.REF_CAMPOS):
        return "incerto", "a entrega mudou durante a leitura; nada gravado nem reenviado"
    # S02-R5 (B5): a conta logada foi conferida agora; registro antigo sem `conta_h` passa a carregar a conta
    envio.marcar(ant["chave"], "confirmado", via="revalidado_ao_vivo",
                 **{**{k: ant[k] for k in envio.REF_CAMPOS if ant.get(k) is not None}, "conta_h": conta_h})
    return "confirmado", "o destino registrado voltou a ser o chat proprio desta conta; nada reenviado"


def reconciliar_incertos() -> list[dict]:
    """Reconciliacao SOMENTE LEITURA das tentativas sem desfecho: le no chat proprio a mensagem com o id registrado. Confirma
    quando acha a mensagem certa aceita; senao a chave continua bloqueada. Nunca dispara, nunca libera reenvio.
    Devolve [{chave, estado: 'confirmado'|'incerto'|'sem_leitura', motivo}]. Le e grava sob a mesma trava do envio, e a
    lista de pendencias e relida ja dentro dela."""
    def _r(x, estado, motivo):
        return {"chave": x["chave"], "estado": estado, "motivo": motivo}

    ilegivel = [{"chave": "*", "estado": "sem_leitura", "motivo": "diario de envio ilegivel"}]
    try:
        previa = envio.pendentes() + envio.contestados()
    except envio.DiarioIlegivel:
        return ilegivel
    if not previa:
        return []
    quem = _posse_quem()
    try:
        with trava.aguardar("whatsapp-envio", espera_max_s=envio.limitar(60.0)):
            ok_posse, motivo = _adquirir_posse_zap(quem, espera_max_s=envio.limitar(60.0))
            if not ok_posse:
                return [_r(x, "sem_leitura", f"posse indisponivel: {motivo}") for x in previa]
            pend = previa
            try:
                pend = envio.pendentes()
                contest = envio.contestados()
                if not pend and not contest:
                    return []
                with sync_playwright() as p:
                    porta = _conectar_porta(p)
                    if porta is None or not porta.preparar():
                        return [_r(x, "sem_leitura", "aba ou wa-js indisponivel") for x in pend + contest]
                    st = porta.estado()
                    esperado = carregar_destino_config()
                    if st.get("autenticado") is not True or not esperado or _digitos_conta(st.get("conta")) != esperado:
                        return [_r(x, "sem_leitura", "sessao ou conta logada nao confere com a esperada") for x in pend + contest]
                    ids = _ids_proprios(st)
                    fixar = getattr(porta, "fixar_conta", None)
                    if callable(fixar):
                        fixar(esperado)
                    conta_h = envio.hash_id(esperado)
                    return ([_r(x, *_reconciliar(porta, x["chave"], x, ids, conta_h)) for x in pend]
                            + [_r(x, *_revalidar_contestado(x, ids, conta_h)) for x in contest])
            except envio.DiarioIlegivel:
                return ilegivel
            except Exception as exc:  # noqa: BLE001
                return [_r(x, "sem_leitura", f"falha na leitura ({type(exc).__name__})") for x in pend]
            finally:
                try:
                    _soltar_posse_zap(quem)
                except Exception as exc:  # noqa: BLE001
                    _aviso_limpeza("a posse da aba", exc)
    except trava.TravaOcupada:
        return [_r(x, "sem_leitura", "outro envio em andamento") for x in previa]


def main() -> int:
    parser = argparse.ArgumentParser(description="Rastreador de precos dos 4 robos aspiradores.")
    parser.add_argument("--enviar-zap", action="store_true", help="Envia o resumo pelo nav-zap.")
    parser.add_argument("--primeira-vez", action="store_true", help="Inclui analise pre-Black Friday.")
    parser.add_argument("--sem-persistir", action="store_true", help="Teste: nao grava estado, historico nem banco.")
    args = parser.parse_args()

    PRIVADO_DIR.mkdir(parents=True, exist_ok=True)
    return ciclo.executar_ciclo(
        rotulo="robos",
        origem="rastreador-robos",
        coletar=coletar_precos,
        montar_mensagem=montar_mensagem,
        estado_path=ESTADO_PATH,
        hist_path=HIST_PATH,
        enviar_zap=args.enviar_zap,
        enviar_fn=enviar_whatsapp,
        primeira_vez=args.primeira_vez,
        persistir=not args.sem_persistir,
    )


if __name__ == "__main__":
    sys.exit(main())
