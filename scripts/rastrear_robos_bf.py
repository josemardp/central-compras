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
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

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


# ============================================================================ envio seguro ao chat proprio (S02)
# Regras (radar/envio.py tem o contrato completo):
# - destino pela IDENTIDADE: a conta logada tem de ser a conta esperada (config privada) e a conversa aberta tem de ter o id
#   da propria conta (telefone@c.us ou lid). Titulo exibido, fim do numero e texto parecido nunca escolhem a conversa;
# - a caixa de busca nao e tocada; rascunho preexistente no chat proprio nao e apagado (o envio desiste antes de digitar);
# - sucesso so com mensagem NOVA de saida, com o mesmo texto, no chat certo, aceita pelo servico (ack >= 1);
# - antes do Enter grava 'enter' no diario; depois do Enter qualquer duvida vira [incerto] e nada repete sozinho;
# - os motivos nunca levam telefone, titulo, nome ou trecho da mensagem.
WAJS_PATH = Path(r"C:\projetos\skills-pessoais\sec-relatorio-whatsapp\vendor\wppconnect-wa.js")
COMPOSER = '#main footer div[contenteditable="true"]'
ESPERA_CONFIRMACAO_S = 20.0
ACK_NOME = {-1: "erro no servico", 0: "pendente no aparelho", 1: "aceito pelo servico", 2: "entregue", 3: "lido", 4: "reproduzido"}

JS_PORTA = r"""async (a) => {
  const W = window.WPP;
  const ser = x => !x ? null : (typeof x === 'string' ? x : (x._serialized || null));
  const pronto = !!(W && W.isReady && W.conn && W.conn.isMainReady && W.conn.isMainReady());
  if (a.op === 'estado') {
    if (!pronto) return {pronto: false};
    let ativo = null;
    try { const c = W.chat.getActiveChat(); ativo = c ? ser(c.id) : null; } catch (e) {}
    return {pronto: true, autenticado: !!(W.conn.isAuthenticated && W.conn.isAuthenticated()),
            conta: ser(W.conn.getMyUserId && W.conn.getMyUserId()),
            lid: ser(W.conn.getMyUserLid && W.conn.getMyUserLid()), ativo};
  }
  if (!pronto) throw new Error('wa-js nao pronta');
  if (a.op === 'chats') {
    return W.whatsapp.ChatStore.getModelsArray().filter(c => a.ids.includes(ser(c.id))).map(c => ({id: ser(c.id), t: c.t || 0}));
  }
  if (a.op === 'abrir') { await W.chat.openChatBottom(a.id); const c = W.chat.getActiveChat(); return c ? ser(c.id) : null; }
  if (a.op === 'mensagens') {
    const ms = await W.chat.getMessages(a.id, {count: a.n});
    return (ms || []).map(m => ({id: ser(m.id), fromMe: !!(m.id && m.id.fromMe), t: m.t || 0,
                                 ack: (m.ack === undefined ? null : m.ack), body: (m.type === 'chat' ? m.body : '') || ''}));
  }
  if (a.op === 'busca') {
    const el = document.querySelector('#side input[role="textbox"], #side div[contenteditable="true"]');
    return el ? String(el.value !== undefined ? el.value : el.innerText || '') : null;
  }
  throw new Error('operacao desconhecida');
}"""


def garantir_zap_vivo() -> tuple[bool, str]:
    """Sobe/confere o navegador dedicado. Nunca levanta: tempo esgotado e codigo de saida viram motivo."""
    if not ZAP_VIVO_JS.exists():
        return True, "zap-vivo ausente nesta maquina; segue para a aba ja aberta"
    try:
        proc = subprocess.run(["node", str(ZAP_VIVO_JS), "josemardp"], check=False, timeout=90)
    except subprocess.TimeoutExpired:
        return envio.resultado(envio.TEMPO, "zap-vivo nao respondeu em 90 s; nada foi digitado")
    except (OSError, subprocess.SubprocessError) as exc:
        return envio.resultado(envio.SESSAO, f"zap-vivo nao executou ({type(exc).__name__}); nada foi digitado")
    if proc.returncode != 0:
        return envio.resultado(envio.SESSAO, f"zap-vivo devolveu codigo {proc.returncode}; nada foi digitado")
    return True, "zap-vivo ok"


def carregar_destino_config() -> str | None:
    """Telefone da conta esperada (so digitos), da config privada: `conta_esperada` ou, por compatibilidade, `chat_title`
    quando ele e um telefone. Nao ha mais deteccao pela conta logada: ela precisa BATER com esta, nao substitui-la."""
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return None
        for chave_cfg in ("conta_esperada", "chat_title"):
            dig = re.sub(r"\D", "", str(cfg.get(chave_cfg) or ""))
            if 10 <= len(dig) <= 15:
                return dig
    return None


def _digitos_conta(wid: str | None) -> str:
    """'5500900000000:12@c.us' -> '5500900000000'. Lid nao vira telefone."""
    w = str(wid or "")
    if not w.endswith("@c.us"):
        return ""
    return re.sub(r"\D", "", w.split("@")[0].split(":")[0])


class PortaPlaywright:
    """Operacoes na aba ja aberta do WhatsApp Web. Identidade, conversa e mensagens pela wa-js; digitacao pelo teclado da pagina."""

    def __init__(self, page):
        self.pg = page

    def preparar(self, espera_s: float = 20.0) -> bool:
        if not self.pg.evaluate("() => !!(window.WPP && window.WPP.isReady !== undefined)"):
            if not WAJS_PATH.exists():
                return False
            cdp = self.pg.context.new_cdp_session(self.pg)
            try:
                r = cdp.send("Runtime.evaluate", {"expression": WAJS_PATH.read_text(encoding="utf-8")})
                if r.get("exceptionDetails"):
                    return False
            finally:
                cdp.detach()
        limite = time.monotonic() + espera_s
        while time.monotonic() < limite:
            if (self.estado() or {}).get("pronto"):
                return True
            time.sleep(0.5)
        return False

    def _js(self, op: str, **kw):
        return self.pg.evaluate(JS_PORTA, {"op": op, **kw})

    def estado(self) -> dict:
        return self._js("estado") or {}

    def chats_proprios(self, ids: list[str]) -> list[dict]:
        return self._js("chats", ids=list(ids)) or []

    def abrir(self, chat_id: str) -> str | None:
        return self._js("abrir", id=chat_id)

    def mensagens(self, chat_id: str, n: int = 30) -> list[dict]:
        return self._js("mensagens", id=chat_id, n=n) or []

    def busca(self) -> str | None:
        return self._js("busca")

    def composer_pronto(self, timeout_ms: int = 20000) -> bool:
        try:
            self.pg.wait_for_selector(COMPOSER, state="visible", timeout=timeout_ms)
            return True
        except Exception:  # noqa: BLE001
            return False

    def composer_linhas(self) -> list[str]:
        return [t for t in self.pg.locator(COMPOSER).first.locator("p, div[dir]").all_inner_texts() if t.strip()]

    def digitar(self, linhas: list[str]) -> None:
        self.pg.locator(COMPOSER).first.click()
        for i, linha in enumerate(linhas):
            if linha:
                self.pg.keyboard.insert_text(linha)
            if i < len(linhas) - 1:
                self.pg.keyboard.press("Shift+Enter")
            if i % 8 == 7:
                self.pg.wait_for_timeout(150)  # respiro: o WhatsApp perdia linhas quando a aba estava lenta
        time.sleep(0.8)

    def limpar_composer(self) -> None:
        self.pg.locator(COMPOSER).first.click()
        self.pg.keyboard.press("Control+A")
        self.pg.keyboard.press("Backspace")

    def enter(self) -> None:
        self.pg.keyboard.press("Enter")


def _norm_linhas(linhas: list[str]) -> list[str]:
    return [linha.replace("*", "").strip() for linha in linhas if linha.strip()]


def _ids_proprios(st: dict) -> list[str]:
    ids = []
    dig = _digitos_conta(st.get("conta"))
    if dig:
        ids.append(f"{dig}@c.us")
    lid = str(st.get("lid") or "")
    if lid.endswith("@lid"):
        ids.append(lid)
    return ids


def _desfazer_digitacao(porta, alvo: str, ids: list[str], linhas: list[str]) -> str:
    """Tira da caixa o texto que ESTE envio digitou (a caixa estava vazia antes). Reabre o chat proprio se outra conversa
    tiver sido aberta no meio, e so apaga se a caixa tiver exatamente o nosso texto."""
    try:
        if (porta.estado() or {}).get("ativo") not in ids:
            if porta.abrir(alvo) not in ids:
                return "texto digitado pode ter ficado como rascunho no chat proprio"
        if _norm_linhas(porta.composer_linhas()) == _norm_linhas(linhas):
            porta.limpar_composer()
            return "texto digitado retirado da caixa"
        return "caixa com conteudo diferente do digitado; nada apagado"
    except Exception:  # noqa: BLE001
        return "nao foi possivel conferir a caixa depois da falha"


def _conferir_saida(porta, chat_ids: list[str], h: str, antes: set[str] | None, desde_epoch: float) -> tuple[str, int | None]:
    """Procura mensagem de saida com o mesmo texto. Devolve ('confirmada'|'pendente'|'diferente'|'nada', ack)."""
    melhor, ack_melhor, diferente = "nada", None, False
    for cid in chat_ids:
        for m in porta.mensagens(cid, 30):
            if not m.get("fromMe"):
                continue
            if (m.get("id") in antes) if antes is not None else float(m.get("t") or 0) < desde_epoch:
                continue  # com a lista anterior ao Enter, 'nova' e id novo; sem ela (reconciliacao), vale o horario
            if envio.hash_texto(m.get("body") or "") != h:
                diferente = True
                continue
            ack = m.get("ack")
            if isinstance(ack, int) and ack >= 1:
                return "confirmada", ack
            melhor, ack_melhor = "pendente", ack
    if melhor == "nada" and diferente:
        return "diferente", None
    return melhor, ack_melhor


def _enviar_na_porta(porta, esperado: str | None, mensagem: str, chave_envio: str,
                     espera_confirmacao_s: float | None = None) -> tuple[bool, str, bool]:
    """Uma tentativa completa. Devolve (ok, info, pode_repetir). Nunca levanta."""
    espera_confirmacao_s = ESPERA_CONFIRMACAO_S if espera_confirmacao_s is None else espera_confirmacao_s
    linhas = mensagem.rstrip("\n").split("\n")
    h = envio.hash_texto(mensagem)
    apertou = digitou = False
    alvo, ids = None, []
    try:
        if not esperado:
            return (*envio.resultado(envio.DESTINO_AUSENTE, "conta esperada nao configurada; nada foi digitado"), False)
        st = porta.estado()
        if not st.get("pronto") or not st.get("autenticado", True):
            return (*envio.resultado(envio.SESSAO, "WhatsApp Web sem sessao pronta; nada foi digitado"), True)
        if _digitos_conta(st.get("conta")) != esperado:
            return (*envio.resultado(envio.DESTINO_AMBIGUO, "conta logada difere da conta esperada; nada foi digitado"), False)
        ids = _ids_proprios(st)

        # Tentativa anterior com a mesma chave: nunca apertar Enter de novo; so reconciliar lendo o chat.
        ant = envio.ultimo(chave_envio)
        if ant and ant.get("estado") in ("confirmado", "reconciliado"):
            return (*envio.resultado(envio.CONFIRMADO, "ja confirmado antes com esta chave; nada reenviado"), False)
        if ant and ant.get("estado") in ("enter", "incerto", "ilegivel"):
            try:
                desde = dt.datetime.strptime(str(ant.get("ts")), "%Y-%m-%d %H:%M:%S").timestamp() - 120
            except ValueError:
                desde = 0.0
            achado, ack = _conferir_saida(porta, ids, str(ant.get("hash_texto") or ""), None, desde)
            if achado == "confirmada":
                envio.marcar(chave_envio, "reconciliado", ack=ack)
                return (*envio.resultado(envio.CONFIRMADO, f"reconciliado: a mensagem ja estava no chat proprio ({ACK_NOME.get(ack, ack)}); nada reenviado"), False)
            envio.marcar(chave_envio, "incerto", motivo="reconciliacao sem prova")
            return (*envio.resultado(envio.INCERTO, "tentativa anterior com Enter sem confirmacao; nao repito sem reconciliar"), False)

        candidatos = porta.chats_proprios(ids)
        if not candidatos:
            return (*envio.resultado(envio.DESTINO_AUSENTE, "chat proprio nao encontrado pela identidade da conta; nada foi digitado"), False)
        alvo = max(candidatos, key=lambda c: c.get("t") or 0)["id"]
        if alvo not in ids:
            return (*envio.resultado(envio.DESTINO_AMBIGUO, "candidato fora da identidade da conta; nada foi digitado"), False)
        if porta.abrir(alvo) not in ids or (porta.estado() or {}).get("ativo") not in ids:
            return (*envio.resultado(envio.DESTINO_AMBIGUO, "a conversa aberta nao e o chat proprio; nada foi digitado"), False)
        if not porta.composer_pronto(20000):
            return (*envio.resultado(envio.ANTES_ENTER, "caixa de mensagem nao ficou pronta em 20 s"), True)
        if porta.composer_linhas():
            return (*envio.resultado(envio.ANTES_ENTER, "rascunho preexistente no chat proprio; preservado, nada foi digitado"), False)

        antes = {m.get("id") for m in porta.mensagens(alvo, 30)}
        digitou = True
        porta.digitar(linhas)
        if _norm_linhas(porta.composer_linhas()) != _norm_linhas(linhas):
            return (*envio.resultado(envio.ANTES_ENTER, "texto digitado divergiu do esperado; " + _desfazer_digitacao(porta, alvo, ids, linhas)), True)

        # Conferencia imediatamente antes do Enter: conta, conversa e texto.
        st2 = porta.estado() or {}
        if _digitos_conta(st2.get("conta")) != esperado or st2.get("ativo") != alvo:
            return (*envio.resultado(envio.ANTES_ENTER, "conta ou conversa mudou antes do Enter; " + _desfazer_digitacao(porta, alvo, ids, linhas)), True)
        if _norm_linhas(porta.composer_linhas()) != _norm_linhas(linhas):
            return (*envio.resultado(envio.ANTES_ENTER, "texto mudou antes do Enter; " + _desfazer_digitacao(porta, alvo, ids, linhas)), True)
        try:
            envio.marcar(chave_envio, "enter", hash_texto=h)
        except OSError:
            return (*envio.resultado(envio.ANTES_ENTER, "diario de envio indisponivel; " + _desfazer_digitacao(porta, alvo, ids, linhas)), False)

        apertou = True
        porta.enter()

        limite = time.monotonic() + espera_confirmacao_s
        achado, ack = "nada", None
        while True:
            time.sleep(1.0)
            achado, ack = _conferir_saida(porta, [alvo], h, antes, 0.0)
            if achado == "confirmada" or time.monotonic() >= limite:
                break
        if achado == "confirmada":
            envio.marcar(chave_envio, "confirmado", ack=ack)
            return (*envio.resultado(envio.CONFIRMADO, f"mensagem nova no chat proprio ({ACK_NOME.get(ack, ack)})"), False)
        if achado == "pendente":
            motivo = f"mensagem registrada no chat, sem aceite do servico ({ACK_NOME.get(ack, ack)})"
        elif achado == "diferente":
            motivo = "apareceu mensagem nova com texto diferente do esperado"
        else:
            sobrou = _norm_linhas(porta.composer_linhas()) == _norm_linhas(linhas)
            motivo = "Enter sem efeito visivel" + ("; " + _desfazer_digitacao(porta, alvo, ids, linhas) if sobrou else "")
        envio.marcar(chave_envio, "incerto", motivo=motivo[:80])
        return (*envio.resultado(envio.INCERTO, motivo + "; nao repito sem reconciliar"), False)
    except Exception as exc:  # noqa: BLE001
        nome = type(exc).__name__
        if apertou:
            try:
                envio.marcar(chave_envio, "incerto", motivo=f"excecao {nome}")
            except OSError:
                pass
            return (*envio.resultado(envio.INCERTO, f"excecao depois do Enter ({nome}); nao repito sem reconciliar"), False)
        desfeito = _desfazer_digitacao(porta, alvo, ids, linhas) if digitou else "nada foi digitado"
        cod = envio.TEMPO if "timeout" in nome.lower() else envio.SESSAO
        return (*envio.resultado(cod, f"excecao antes do Enter ({nome}); {desfeito}"), True)


def _enviar_uma_vez(mensagem: str, chave_envio: str) -> tuple[bool, str, bool]:
    """Uma tentativa pela aba ja aberta na porta 9230 (nunca abre outra aba)."""
    inicio = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with sync_playwright() as p:
            br = p.chromium.connect_over_cdp(CDP_URL)
            pg = next((x for c in br.contexts for x in c.pages if "web.whatsapp.com" in x.url), None)
            if pg is None:
                return (*envio.resultado(envio.SESSAO, "aba do WhatsApp Web nao encontrada na porta 9230; nada foi digitado"), True)
            porta = PortaPlaywright(pg)
            if not porta.preparar():
                return (*envio.resultado(envio.SESSAO, "wa-js indisponivel: identidade nao verificavel; nada foi digitado"), True)
            return _enviar_na_porta(porta, carregar_destino_config(), mensagem, chave_envio)
    except Exception as exc:  # noqa: BLE001 - CDP caido, aba recarregando etc. (_enviar_na_porta ja trata o que vem depois do Enter)
        nome = type(exc).__name__
        if envio.houve_enter_desde(chave_envio, inicio):
            return (*envio.resultado(envio.INCERTO, f"excecao na conexao ({nome}) com Enter registrado"), False)
        return (*envio.resultado(envio.TEMPO if "timeout" in nome.lower() else envio.SESSAO, f"falha na conexao com a aba ({nome}); nada foi digitado"), True)


def _adquirir_posse_zap(quem: str, espera_max_s: int = 300, intervalo_s: float = 5.0) -> tuple[bool, str]:
    """Adquire a posse compartilhada da aba do WhatsApp (zap-posse.py) antes de digitar ou trocar conversa."""
    if not ZAP_POSSE_PY.exists():
        return True, "sem zap-posse.py"
    prazo = time.monotonic() + max(0, espera_max_s)
    ultimo_msg = ""
    while True:
        try:
            proc = subprocess.run(
                [sys.executable, str(ZAP_POSSE_PY), "pegar", "josemardp", "--quem", quem],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"erro ao adquirir posse do WhatsApp ({type(exc).__name__})"
        saida = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0:
            return True, saida or "posse adquirida"
        if proc.returncode != 2:
            return False, f"erro ao adquirir posse do WhatsApp (codigo {proc.returncode}): {saida[:120]}"
        ultimo_msg = saida or "WhatsApp ocupado por outra sessao"
        restante = prazo - time.monotonic()
        if restante <= 0:
            return False, ultimo_msg[:160]
        time.sleep(min(intervalo_s, restante))


def _soltar_posse_zap(quem: str) -> None:
    """Libera a posse da aba do WhatsApp ao concluir ou falhar o envio."""
    if not ZAP_POSSE_PY.exists():
        return
    try:
        subprocess.run(
            [sys.executable, str(ZAP_POSSE_PY), "soltar", "josemardp", "--quem", quem],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def enviar_whatsapp(mensagem: str, tentativas: int = 3) -> tuple[bool, str]:
    """Envia ao chat proprio. Devolve sempre (ok, info) com codigo de radar/envio.py; nunca levanta.
    Trava de envio e posse da aba sao liberadas em toda saida."""
    quem = "central-compras: envio whatsapp"
    chave_envio = envio.chave_atual(mensagem)
    inicio = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        # Um envio por vez na aba compartilhada: relatorio e alerta urgente nao podem digitar ao mesmo tempo.
        with trava.aguardar("whatsapp-envio", espera_max_s=300):
            ok_posse, motivo_posse = _adquirir_posse_zap(quem)
            if not ok_posse:
                return envio.resultado(envio.POSSE, f"posse da aba indisponivel: {motivo_posse}")
            try:
                return _enviar_com_retentativas(mensagem, tentativas, chave_envio)
            finally:
                _soltar_posse_zap(quem)
    except trava.TravaOcupada:
        return envio.resultado(envio.POSSE, "WhatsApp ocupado por outro envio ha mais de 5 min")
    except Exception as exc:  # noqa: BLE001 - o canal nunca derruba quem chamou
        if envio.houve_enter_desde(chave_envio, inicio):
            return envio.resultado(envio.INCERTO, f"erro inesperado ({type(exc).__name__}) depois do Enter")
        return envio.resultado(envio.ANTES_ENTER, f"erro inesperado ({type(exc).__name__}) antes do Enter")


def _enviar_com_retentativas(mensagem: str, tentativas: int, chave_envio: str | None = None) -> tuple[bool, str]:
    """Repete so o que falhou comprovadamente antes do Enter e pode melhorar sozinho (sessao, tempo, caixa lenta)."""
    chave_envio = chave_envio or envio.chave_atual(mensagem)
    ok_vivo, info_vivo = garantir_zap_vivo()
    if not ok_vivo:
        return False, info_vivo
    info = "sem tentativa"
    feitas = 0
    for n in range(1, tentativas + 1):
        feitas = n
        ok, info, pode_repetir = _enviar_uma_vez(mensagem, chave_envio)
        if ok:
            return True, info + (f" | tentativa {n}" if n > 1 else "")
        if not pode_repetir or envio.codigo(info) not in envio.ANTES_DO_ENTER:
            break
        if n < tentativas:
            time.sleep(8 * n)
    return False, f"{info} (apos {feitas} tentativa(s))"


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
