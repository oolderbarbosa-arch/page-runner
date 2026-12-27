import json
import os
import random
import re
import time
import requests
from playwright.sync_api import sync_playwright

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

ITEMS = json.loads(os.environ["CONFIG_AMAZON"])
PRECO_MINIMO_SANIDADE = 50.00

SELETORES_PRECO = [
    "#corePriceDisplay_desktop_feature_div .priceToPay",
    "#corePrice_feature_div .priceToPay",
    "#apex_desktop .priceToPay",
    "#corePriceDisplay_desktop_feature_div .a-price .a-offscreen",
    "#corePrice_feature_div .a-price .a-offscreen",
    "#price_inside_buybox",
    "#newBuyBoxPrice",
    "#desktop_buybox .a-price .a-offscreen",
    "#olp_feature_div .a-price .a-offscreen",
    "#olp-upd-new-used .a-price .a-offscreen",
    "#mbc .a-price .a-offscreen",
]


def avisar_celular(titulo, mensagem):
    topico = os.environ["NTFY_TOPIC"].strip()
    requests.post(
        f"https://ntfy.sh/{topico}",
        data=mensagem.encode("utf-8"),
        headers={"Title": titulo.encode("utf-8")},
    )


def extrair_preco_br(texto):
    if not texto:
        return None
    limpo = re.sub(r"\s+", "", texto)
    match = re.search(r"R\$?([\d\.]+(?:,\d{2})?)", limpo)
    if not match:
        return None
    valor_str = match.group(1).replace(".", "").replace(",", ".")
    try:
        return float(valor_str)
    except ValueError:
        return None


def parece_captcha(texto):
    t = texto.lower()
    sinais = [
        "digite os caracteres que você vê",
        "enter the characters you see below",
        "sorry, we just need to make sure you're not a robot",
        "validatecaptcha",
        "robot check",
    ]
    return any(s in t for s in sinais)


def coletar_precos_seletores(page, seletores):
    precos = []
    for seletor in seletores:
        for loc in page.locator(seletor).all():
            texto = loc.text_content() or ""
            preco = extrair_preco_br(texto)
            if preco and preco >= PRECO_MINIMO_SANIDADE:
                precos.append(preco)
    return precos


def buscar_menor_preco_na_pagina(page):
    precos = coletar_precos_seletores(page, SELETORES_PRECO)

    if not precos:
        btn_opcoes = page.locator(
            "#buybox-see-all-buying-choices a, #buybox-see-all-buying-choices-announce"
        ).first
        if btn_opcoes.count() > 0:
            try:
                btn_opcoes.click(timeout=5000)
                page.wait_for_selector("#all-offers-display", timeout=8000)
                page.wait_for_timeout(1500)
                precos = coletar_precos_seletores(
                    page,
                    [
                        "#aod-offer-price .a-price .a-offscreen",
                        "#aod-pinned-offer .a-price .a-offscreen",
                    ],
                )
            except Exception:
                pass

    return min(precos) if precos else None


def checar_item(page, tag, item):
    page.goto(item["url"], wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(2000)

    corpo = page.inner_text("body")
    if parece_captcha(corpo):
        print(f"[BLOQUEIO] {tag}: captcha detectado.")
        return

    preco = buscar_menor_preco_na_pagina(page)

    if preco is None:
        print(f"[SEM PREÇO] {tag}: indisponível ou sem oferta visível.")
        return

    teto = float(item["max_price"])
    if preco <= teto:
        preco_fmt = f"R$ {preco:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        teto_fmt = f"R$ {teto:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        print(f"[ALERTA] {tag}: dentro do teto, notificação enviada.")
        avisar_celular(
            f"{item['name']} POR {preco_fmt}!",
            f"Abaixo do teto ({teto_fmt})!\n{item['url']}",
        )
    else:
        print(f"[OK] {tag}: acima do teto.")


with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    ctx = browser.new_context(
        user_agent=USER_AGENT,
        locale="pt-BR",
        timezone_id="America/Sao_Paulo",
        extra_http_headers={
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    page = ctx.new_page()

    for i, item in enumerate(ITEMS, 1):
        try:
            checar_item(page, f"AMZ #{i}", item)
        except Exception as e:
            print(f"[ERRO] AMZ #{i}: {type(e).__name__}")
            try:
                page.close()
            except Exception:
                pass
            page = ctx.new_page()

        if i < len(ITEMS):
            time.sleep(random.uniform(2.5, 4.5))

    ctx.close()
    browser.close()
