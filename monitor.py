import email
import imaplib
import json
import os
import re
import time
import requests
from playwright.sync_api import sync_playwright

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

COOKIE_FILE = "session_cookies.json"
CONFIG = json.loads(os.environ["CONFIG_LOJAS"])


def avisar_celular(titulo, mensagem):
    topico = os.environ["NTFY_TOPIC"].strip()
    requests.post(
        f"https://ntfy.sh/{topico}",
        data=mensagem.encode("utf-8"),
        headers={"Title": titulo.encode("utf-8")},
    )


def carregar_cookies_playwright(raw_json):
    mapa_samesite = {
        "strict": "Strict",
        "lax": "Lax",
        "no_restriction": "None",
        "none": "None",
    }
    cookies_validos = []
    for c in json.loads(raw_json):
        cookie = {
            "name": c["name"],
            "value": c["value"],
            "domain": c["domain"],
            "path": c.get("path", "/"),
            "secure": bool(c.get("secure", False)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        ss = str(c.get("sameSite", "")).lower()
        if ss in mapa_samesite:
            cookie["sameSite"] = mapa_samesite[ss]
        if "expirationDate" in c and c["expirationDate"]:
            cookie["expires"] = float(c["expirationDate"])
        elif "expires" in c and c["expires"]:
            cookie["expires"] = float(c["expires"])
        cookies_validos.append(cookie)
    return cookies_validos


def conectar_gmail():
    gmail_user = os.environ["GMAIL_USER"].strip()
    gmail_pass = os.environ["GMAIL_APP_PASS"].strip().replace(" ", "")
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    mail.login(gmail_user, gmail_pass)
    return mail


def obter_ultimo_uid(remetente):
    mail = conectar_gmail()
    mail.select("INBOX")
    status, data = mail.uid("search", None, f'(FROM "{remetente}")')
    mail.logout()
    uids = data[0].split() if status == "OK" and data[0] else []
    return int(uids[-1]) if uids else 0


def aguardar_codigo(remetente, padrao_regex, uid_anterior, timeout=60):
    inicio = time.time()
    while time.time() - inicio < timeout:
        time.sleep(4)
        mail = conectar_gmail()
        mail.select("INBOX")
        status, data = mail.uid("search", None, f'(FROM "{remetente}")')
        uids = data[0].split() if status == "OK" and data[0] else []

        if uids and int(uids[-1]) > uid_anterior:
            novo_uid = uids[-1]
            _, msg_data = mail.uid("fetch", novo_uid, "(RFC822)")
            mail.logout()

            msg = email.message_from_bytes(msg_data[0][1])
            corpo = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        corpo = part.get_payload(decode=True).decode(errors="ignore")
                        break
            else:
                corpo = msg.get_payload(decode=True).decode(errors="ignore")

            match = re.search(padrao_regex, corpo) or re.search(r"\b(\d{6})\b", corpo)
            if match:
                return match.group(1)
        else:
            mail.logout()
    return None


def fazer_login_store2(ctx, page, cfg):
    print("[INFO] S2: Iniciando autenticação...")
    uid_anterior = obter_ultimo_uid(cfg["gmail_from"])

    page.goto(cfg["login_url"], wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(1500)

    inputs = page.locator("input:visible")
    inputs.nth(0).fill(os.environ["STORE2_USER"].strip())
    inputs.nth(1).fill(os.environ["STORE2_PASS"].strip())
    page.get_by_role("button", name="Continuar").click()

    twofa_part = cfg["twofa_url_part"].lower()
    inicio = time.time()
    while time.time() - inicio < 20:
        url_atual = page.url.lower()
        if twofa_part in url_atual:
            break
        if "/login/" not in url_atual:
            print("[INFO] S2: Autenticação concluída direto.")
            break
        page.wait_for_timeout(500)

    if twofa_part in page.url.lower():
        print("[INFO] S2: 2FA-1 selecionando canal...")
        page.wait_for_timeout(1500)
        page.get_by_text("E-mail").first.click(timeout=10000)

        print("[INFO] S2: 2FA-2 clicando continuar...")
        page.wait_for_timeout(500)
        page.get_by_role("button", name="Continuar").click(timeout=10000)

        print("[INFO] S2: 2FA-3 aguardando campo de código...")
        page.wait_for_timeout(2000)
        campo_codigo = page.locator(
            'input[placeholder*="código" i], input[placeholder*="codigo" i], '
            'input[type="tel"]:visible, input[type="number"]:visible, input[type="text"]:visible'
        ).first
        campo_codigo.wait_for(state="visible", timeout=15000)

        print("[INFO] S2: 2FA-4 aguardando e-mail...")
        codigo = aguardar_codigo(cfg["gmail_from"], cfg["code_regex"], uid_anterior, timeout=60)
        if not codigo:
            raise RuntimeError("Timeout aguardando 2FA")

        print("[INFO] S2: 2FA-5 preenchendo código...")
        campo_codigo.click()
        page.keyboard.type(codigo, delay=80)
        page.wait_for_timeout(500)
        page.get_by_role("button", name="Continuar").click(timeout=10000)
        page.wait_for_timeout(4000)

    with open(COOKIE_FILE, "w", encoding="utf-8") as f:
        json.dump(ctx.cookies(), f)
    print("[OK] S2: Sessão salva em cache.")


def bloquear_pesados(route):
    if route.request.resource_type in ("image", "media", "font"):
        route.abort()
    else:
        route.continue_()


def criar_pagina_rapida(context):
    page = context.new_page()
    page.route("**/*", bloquear_pesados)
    return page


def parece_bloqueio(texto):
    t = texto.lower().strip()
    if len(t) < 80:
        return True
    sinais = [
        "just a moment",
        "access denied",
        "attention required",
        "enable javascript and cookies",
        "performing security verification",
        "protect against malicious bots",
    ]
    return any(s in t for s in sinais)


def abrir_e_ler_texto(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=25000)
    try:
        page.wait_for_load_state("networkidle", timeout=2000)
    except Exception:
        pass
    page.wait_for_timeout(500)
    return page.inner_text("body")


def checar_produto(page, tag, item, texto_ja_lido=None):
    texto = texto_ja_lido if texto_ja_lido is not None else abrir_e_ler_texto(page, item["url"])
    if parece_bloqueio(texto):
        print(f"[BLOQUEIO] {tag}: ignorado.")
        return

    status_atual = item["out_of_stock"]
    if status_atual.lower() not in texto.lower():
        page.wait_for_timeout(3000)
        texto = page.inner_text("body")

    if status_atual.lower() not in texto.lower():
        print(f"[ALERTA] {tag}: alteração detectada, notificação enviada.")
        avisar_celular(
            f"{item['name']} MUDOU!",
            f"'{status_atual}' sumiu da página!\n{item['url']}",
        )
    else:
        print(f"[OK] {tag}: sem alteração.")


def checar_busca_positiva(page, tag, item):
    texto = abrir_e_ler_texto(page, item["url"])
    if parece_bloqueio(texto):
        print(f"[BLOQUEIO] {tag}: ignorado.")
        return

    palavra = item["keyword"]
    if palavra.lower() in texto.lower():
        print(f"[ALERTA] {tag}: correspondência encontrada, notificação enviada.")
        avisar_celular(
            f"{item['name']} ENCONTROU!",
            f"'{palavra}' apareceu na busca!\n{item['url']}",
        )
    else:
        print(f"[OK] {tag}: sem novidade.")


with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)

    # 1. Store 1
    s1 = CONFIG.get("store1")
    if s1:
        try:
            ctx1 = browser.new_context(user_agent=USER_AGENT)
            page1 = criar_pagina_rapida(ctx1)
            page1.goto(s1["login_url"], wait_until="domcontentloaded", timeout=25000)
            page1.wait_for_selector(s1["sel_user"], timeout=15000)
            page1.fill(s1["sel_user"], os.environ["STORE1_USER"].strip())
            page1.fill(s1["sel_pass"], os.environ["STORE1_PASS"].strip())
            page1.click(s1["sel_btn"])
            page1.wait_for_timeout(3500)

            for i, item in enumerate(s1.get("items", []), 1):
                try:
                    checar_produto(page1, f"S1 #{i}", item)
                except Exception as e:
                    print(f"[ERRO] S1 #{i}: {type(e).__name__}")
            ctx1.close()
        except Exception as e:
            print(f"[ERRO] S1 geral: {type(e).__name__}")

    # 2. Store 2
    s2 = CONFIG.get("store2")
    if s2:
        try:
            ctx2 = browser.new_context(user_agent=USER_AGENT)
            if os.path.exists(COOKIE_FILE):
                with open(COOKIE_FILE, "r", encoding="utf-8") as f:
                    ctx2.add_cookies(carregar_cookies_playwright(f.read()))

            page2 = criar_pagina_rapida(ctx2)
            login_tentado = False
            logged_out_text = s2.get("logged_out_text", "").lower()

            for i, item in enumerate(s2.get("items", []), 1):
                try:
                    texto = abrir_e_ler_texto(page2, item["url"])
                    if "login" in page2.url.lower() or (logged_out_text and logged_out_text in texto.lower()):
                        if not login_tentado:
                            login_tentado = True
                            fazer_login_store2(ctx2, page2, s2)
                            texto = abrir_e_ler_texto(page2, item["url"])
                        else:
                            print("[AVISO] S2: sessão não autenticada.")
                            break
                    checar_produto(page2, f"S2 #{i}", item, texto_ja_lido=texto)
                except Exception as e:
                    print(f"[ERRO] S2 #{i}: {type(e).__name__}")
            ctx2.close()
        except Exception as e:
            print(f"[ERRO] S2 geral: {type(e).__name__}")

    # 3. Públicos e Buscas
    ctx3 = browser.new_context(user_agent=USER_AGENT)
    page3 = criar_pagina_rapida(ctx3)

    for i, item in enumerate(CONFIG.get("public_items", []), 1):
        try:
            checar_produto(page3, f"PUB #{i}", item)
        except Exception as e:
            print(f"[ERRO] PUB #{i}: {type(e).__name__}")
            try:
                page3.close()
            except Exception:
                pass
            page3 = criar_pagina_rapida(ctx3)

    for i, item in enumerate(CONFIG.get("positive_searches", []), 1):
        try:
            checar_busca_positiva(page3, f"BUSCA #{i}", item)
        except Exception as e:
            print(f"[ERRO] BUSCA #{i}: {type(e).__name__}")
            try:
                page3.close()
            except Exception:
                pass
            page3 = criar_pagina_rapida(ctx3)

    ctx3.close()
    browser.close()
