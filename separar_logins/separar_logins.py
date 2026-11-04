"""
Separa logins que ENTRAM dos que NÃO ENTRAM no portal SEPLAG-MT.
Só testa login/senha (não baixa holerite). Gera:
  - logins_ok.txt      -> entram
  - logins_falhos.txt  -> não entram (senha errada / inconclusivo)

Uso:  python separar_logins.py
"""
import os
import re
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

ARQUIVO = "lista_de_matr_culas_e_senhas.txt"
URL = "https://servicos.seplag.mt.gov.br/portalservidor/"
WORKERS = 3          # navegadores em paralelo (não exagere pra não bloquear)
TENTATIVAS = 2       # re-tentativas por instabilidade de rede

print_lock = threading.Lock()
LINHA_RE = re.compile(r"Matr[íi]cula:\s*(\d+)\s*\|\s*Senha:\s*(\S+)", re.IGNORECASE)


def parse_lista(texto: str):
    """Extrai (nome, matricula, senha) de cada linha '[NNN] Nome | Matrícula: X | Senha: Y'."""
    creds = []
    for linha in texto.splitlines():
        m = LINHA_RE.search(linha)
        if not m:
            continue
        nome = re.sub(r"^\[\d+\]\s*", "", linha.split("|")[0]).strip()
        creds.append({"nome": nome, "login": m.group(1), "password": m.group(2)})
    return creds


def novo_driver():
    # SEM headless: o portal derruba conexao de navegador headless (ERR_CONNECTION_RESET).
    opts = webdriver.ChromeOptions()
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--ignore-certificate-errors")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--window-size=1100,900")
    return webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=opts)


def abrir_portal(driver, tentativas=4, base=3.0):
    """Carrega o portal com retry por ERR_CONNECTION_RESET / instabilidade de rede."""
    for t in range(1, tentativas + 1):
        try:
            driver.get(URL)
            return
        except Exception:
            if t >= tentativas:
                raise
            time.sleep(base * t)


def testar(cred):
    """Retorna 'OK', 'FALHA' (credencial inválida) ou 'ERRO' (não deu pra verificar)."""
    for tentativa in range(1, TENTATIVAS + 1):
        driver = None
        try:
            driver = novo_driver()
            driver.set_page_load_timeout(45)
            abrir_portal(driver)
            time.sleep(1)

            # fecha aviso inicial se houver
            try:
                btn = WebDriverWait(driver, 1.5).until(
                    lambda d: d.find_element(By.XPATH, "/html/body/div[1]/div[3]/div[3]/div/div[3]/button"))
                driver.execute_script("arguments[0].click();", btn)
                time.sleep(0.3)
            except Exception:
                pass

            wait = WebDriverWait(driver, 30)
            wait.until(lambda d: d.find_element(By.ID, "login")).send_keys(cred["login"])
            wait.until(lambda d: d.find_element(By.ID, "senha")).send_keys(cred["password"])
            driver.find_element(By.CSS_SELECTOR, ".bg1").click()

            # espera o que vier primeiro: erro de credencial OU área logada (link holerite)
            def resultado(d):
                erros = d.find_elements(By.CLASS_NAME, "ui-messages-error")
                if erros and erros[0].is_displayed() and erros[0].text.strip():
                    return "FALHA"
                if d.find_elements(By.CSS_SELECTOR, 'a[href*="holerite"]'):
                    return "OK"
                return False

            return WebDriverWait(driver, 20).until(resultado)

        except TimeoutException:
            if tentativa >= TENTATIVAS:
                return "ERRO"
            time.sleep(2 * tentativa)
        except Exception:
            if tentativa >= TENTATIVAS:
                return "ERRO"
            time.sleep(2 * tentativa)
        finally:
            if driver:
                driver.quit()
    return "ERRO"


def _self_check():
    amostra = "[001] Fulano de Tal | Matrícula: 229211 | Senha: abc123"
    c = parse_lista(amostra)
    assert c == [{"nome": "Fulano de Tal", "login": "229211", "password": "abc123"}], c
    print("self-check OK")


def main():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))  # lê e grava os .txt ao lado deste script
    with open(ARQUIVO, encoding="utf-8") as f:
        creds = parse_lista(f.read())
    total = len(creds)
    print(f"Credenciais lidas: {total}\n")

    ok, falha = [], []
    feito = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(testar, c): c for c in creds}
        for fut in as_completed(futs):
            c = futs[fut]
            r = fut.result()
            (ok if r == "OK" else falha).append((c, r))
            feito += 1
            with print_lock:
                tag = {"OK": "ENTRA ", "FALHA": "NAO    ", "ERRO": "ERRO   "}[r]
                print(f"[{feito:03d}/{total}] {tag} {c['login']:>8}  {c['nome']}")

    # logins_ok.txt: so 'matricula;senha' -> colavel direto no "Colar em Massa" do robo
    with open("logins_ok.txt", "w", encoding="utf-8") as f:
        for c, _ in ok:
            f.write(f"{c['login']};{c['password']}\n")
    with open("logins_falhos.txt", "w", encoding="utf-8") as f:
        for c, r in falha:
            f.write(f"{c['login']};{c['password']}  # {c['nome']}  [{r}]\n")

    print(f"\nResumo: {len(ok)} entram | {len(falha)} nao entram")
    print("Gerados: logins_ok.txt  e  logins_falhos.txt")


if __name__ == "__main__":
    if "test" in sys.argv:
        _self_check()
    else:
        main()
