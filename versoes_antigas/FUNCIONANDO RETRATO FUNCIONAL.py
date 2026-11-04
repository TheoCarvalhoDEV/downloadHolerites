import os
import base64
import shutil
import time
import logging
import threading
import subprocess
import re
import random
from datetime import datetime
from unicodedata import normalize
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Any, Tuple, Optional

# --- GUI Imports (CustomTkinter & Tkinter Dialogs) ---
import tkinter as tk
from tkinter import filedialog, messagebox
import customtkinter as ctk

# --- Selenium Imports ---
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.action_chains import ActionChains
from selenium.common.exceptions import TimeoutException, NoSuchElementException, WebDriverException
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.print_page_options import PrintOptions
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

# ==============================================================================
# --- ADAPTADORES PARA GUI ---
# ==============================================================================

class TextHandler(logging.Handler):
    """Redireciona logs para o Widget de Texto da GUI com segurança de thread."""
    def __init__(self, text_widget):
        super().__init__()
        self.text_widget = text_widget

    def emit(self, record):
        msg = self.format(record)
        def append():
            try:
                self.text_widget.configure(state='normal')
                self.text_widget.insert("end", msg + '\n')
                self.text_widget.see("end")
                self.text_widget.configure(state='disabled')
            except Exception:
                pass
        self.text_widget.after(0, append)

# ==============================================================================
# --- LÓGICA DO ROBÔ (ORIGINAL PRESERVADA) ---
# ==============================================================================

shutdown_event = threading.Event()
logins_falhos = []
logins_falhos_lock = threading.Lock()
clientes_com_erro = []  # pastas que ficaram no computador por erro (não foram ao Drive)

ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')

class WebDriverContext:
    def __init__(self, temp_download_dir: str):
        self.temp_download_dir = temp_download_dir
        self.driver: Optional[webdriver.Chrome] = None

    def __enter__(self) -> webdriver.Chrome:
        chrome_options = webdriver.ChromeOptions()
        prefs = {
            "download.default_directory": self.temp_download_dir,
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "plugins.always_open_pdf_externally": True,
            "profile.default_content_settings.popups": 0,
        }
        chrome_options.add_experimental_option("prefs", prefs)
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--ignore-certificate-errors")
        chrome_options.add_argument("--allow-running-insecure-content")
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_argument("--remote-allow-origins=*")
        
        try:
            service = Service(ChromeDriverManager().install())
            self.driver = webdriver.Chrome(service=service, options=chrome_options)
            return self.driver
        except WebDriverException as e:
            logging.error(f"Erro ao iniciar WebDriver: {e}")
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.driver:
            self.driver.quit()

def carregar_pagina_com_retry(driver, url: str, max_tentativas: int = 4, delay_base: float = 3.0) -> bool:
    """Carrega uma página no driver com suporte a retentativas em caso de instabilidade de rede (ex: ERR_CONNECTION_RESET)."""
    for tentativa in range(1, max_tentativas + 1):
        if shutdown_event.is_set():
            return False
        try:
            driver.get(url)
            return True
        except Exception as e:
            msg = str(e)
            if tentativa < max_tentativas and not shutdown_event.is_set():
                espera = delay_base * tentativa
                logging.warning(f"Tentativa {tentativa}/{max_tentativas} de carregar portal falhou (Erro de conexão/rede). Reconectando em {espera:.1f}s...")
                time.sleep(espera)
            else:
                logging.error(f"Falha ao carregar portal após {max_tentativas} tentativas: {e}")
                raise

def sanitizar_nome_pasta(nome: str) -> str:
    try:
        nome_normalizado = normalize('NFKD', nome).encode('ASCII', 'ignore').decode('ASCII')
        nome_sanitizado = re.sub(r'[<>:"/\\|?*]', '', nome_normalizado)
        return ' '.join(nome_sanitizado.split()).strip()
    except Exception:
        return "NOME_INVALIDO"

def verificar_arquivo_baixado(caminho_arquivo: str, timeout: int = 30) -> bool:
    tempo_inicio = time.time()
    while time.time() - tempo_inicio < timeout:
        if shutdown_event.is_set(): return False
        if os.path.exists(caminho_arquivo):
            try:
                t1 = os.path.getsize(caminho_arquivo)
                time.sleep(1)
                t2 = os.path.getsize(caminho_arquivo)
                if t1 == t2 and t1 > 0: return True
            except OSError: pass
        time.sleep(0.5)
    return False

def nome_holerite(vinculo, info, contagem, cont_nomes) -> str:
    """Nome final do PDF. Chamar para TODOS os itens do vínculo, em ordem, para os sufixos [01], [02] baterem."""
    mes = info['data'].strftime('%m')
    ano = info['data'].strftime('%Y')
    nome_base = f"{mes} {vinculo} {ano}"
    
    if 'rescisão' in info['descricao'].lower() or 'rescisao' in info['descricao'].lower():
        # Mais de uma rescisão no mês: a 1ª mantém o nome antigo, as seguintes ganham [02], [03]...
        chave_resc = f"{nome_base} [Rescisao]"
        cont_nomes[chave_resc] = cont_nomes.get(chave_resc, 0) + 1
        n = cont_nomes[chave_resc]
        nome_final = f"{chave_resc}.pdf" if n == 1 else f"{chave_resc} [{str(n).zfill(2)}].pdf"
    else:
        chave = info['data'].strftime('%m%Y')
        if contagem.get(chave, 0) > 1:
            cont_nomes[nome_base] = cont_nomes.get(nome_base, 0) + 1
            sufixo = f" [{str(cont_nomes[nome_base]).zfill(2)}]"
            nome_final = f"{nome_base}{sufixo}.pdf"
        else:
            nome_final = f"{nome_base}.pdf"
    return nome_final

def renomear_e_mover_arquivo(temp_dir, dest_dir, nome_final):
    os.makedirs(dest_dir, exist_ok=True)
    caminho_dest = os.path.join(dest_dir, nome_final)

    inicio = time.time()
    arquivo_recente = None
    while time.time() - inicio < 60:
        if shutdown_event.is_set(): return False
        try:
            pdfs = [f for f in os.listdir(temp_dir) if f.lower().endswith(".pdf")]
            if pdfs:
                path = max([os.path.join(temp_dir, f) for f in pdfs], key=os.path.getctime)
                if verificar_arquivo_baixado(path, 5):
                    arquivo_recente = path
                    break
        except: pass
        time.sleep(1)

    if not arquivo_recente:
        logging.error(f"Timeout download: {nome_final}")
        return False

    if os.path.exists(caminho_dest):
        try: os.remove(arquivo_recente)
        except: pass
        return True

    try:
        shutil.move(arquivo_recente, caminho_dest)
        logging.info(f"Salvo com sucesso: {nome_final}")
        return True
    except Exception as e:
        logging.error(f"Erro ao mover {os.path.basename(arquivo_recente)}: {e}")
        return False

def clicar_elemento(driver, locator, wait):
    try:
        el = wait.until(EC.element_to_be_clickable(locator))
        driver.execute_script("arguments[0].scrollIntoView({behavior: 'auto', block: 'center'});", el)
        time.sleep(0.5)
        el.click()
        return el
    except:
        try:
            el = wait.until(EC.presence_of_element_located(locator))
            driver.execute_script("arguments[0].click();", el)
            return el
        except Exception as e:
            logging.error(f"Falha clique {locator}: {e}")
            return None

def obter_nome_cliente(wait, login):
    try:
        xpath = "/html/body/div[1]/div[3]/div[3]/div/div/div[1]/div/div/div/div/div/div[2]/p[1]"
        el = wait.until(EC.visibility_of_element_located((By.XPATH, xpath)))
        nome = el.text.strip().split(" - ")[0].strip()
        return sanitizar_nome_pasta(nome)
    except:
        return f"Cliente_{login}"

def obter_vinculo(wait):
    try:
        el = wait.until(EC.visibility_of_element_located((By.XPATH, "//*[contains(text(), 'Vínculo')]")))
        match = re.search(r'\d+', el.text)
        return match.group(0).zfill(2) if match else "01"
    except: return "01"

def extrair_data_desc(texto):
    try:
        partes = texto.split(" - ")
        data = datetime.strptime(partes[0].strip(), "%m/%Y")
        desc = " - ".join(partes[1:]).strip() if len(partes) > 1 else "Normal"
        return data, desc, "COMPLEMENTAR" in desc.upper()
    except: return None, None, False

DRIVE_DIR = r"G:\Drives compartilhados\PRODUÇÃO JURÍDICA\THEO\HOLERITES [2026]"

def enviar_para_drive(path_local: str) -> None:
    """Copia a pasta do cliente para o Drive e, se der certo, guarda a cópia local em <pasta destino>\\CONCLUIDOS."""
    nome = os.path.basename(path_local)
    destino = os.path.join(DRIVE_DIR, nome)
    try:
        shutil.copytree(path_local, destino, dirs_exist_ok=True)
        logging.info(f"Enviado para o Drive: {destino}")
    except Exception as e:
        logging.error(f"Erro ao enviar para o Drive ({path_local}): {e}. Arquivos mantidos no computador.")
        return

    concluidos = os.path.join(os.path.dirname(path_local), "CONCLUIDOS", nome)
    try:
        shutil.copytree(path_local, concluidos, dirs_exist_ok=True)  # junta com o que já estava lá (re-execução)
        shutil.rmtree(path_local)
        logging.info(f"Cópia guardada em: {concluidos}")
    except Exception as e:
        logging.error(f"Erro ao mover para CONCLUIDOS ({path_local}): {e}. Pasta mantida em {path_local}.")

PASTA_RETRATOS = "Retratos Funcionais"

def pasta_do_cliente(pasta_dia, nome) -> str:
    """Onde salvar o cliente: na pasta do dia, ou na pasta (de outro dia, ou a antiga sem data) em que ele
    ficou incompleto — assim retoma de onde parou, sem baixar de novo nem dividir o cliente em duas pastas."""
    raiz = os.path.dirname(pasta_dia)
    outras = [os.path.join(raiz, d) for d in sorted(os.listdir(raiz)) if d != "CONCLUIDOS"]
    for base in [pasta_dia, raiz] + outras:
        if os.path.isdir(os.path.join(base, nome)):
            return base
    return pasta_dia

def ja_salvo(base_dir, *partes) -> bool:
    """Arquivo já está no computador ou no Drive: permite retomar de onde parou após queda/desligamento."""
    return any(os.path.exists(os.path.join(raiz, *partes)) for raiz in (base_dir, DRIVE_DIR))

def salvar_checklist(path_cli, checklist) -> None:
    """Grava _CHECKLIST.txt com todos os holerites captados de cada vínculo e o que já foi salvo."""
    linhas = []
    for vinc, itens in checklist.items():
        linhas.append(f"Vínculo {vinc}  ({sum(h['ok'] for h in itens)}/{len(itens)})")
        linhas += [f"  [{'x' if h['ok'] else ' '}] {h['texto_original']}  ->  {h['nome_final']}" for h in itens]
        linhas.append("")
    try:
        with open(os.path.join(path_cli, "_CHECKLIST.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(linhas))
    except OSError:
        pass

# Anula window.print() para o modal cinza de impressão nunca abrir
ANULA_PRINT = "window.print = function() {};"

URL_RETRATO = "https://servicos.seplag.mt.gov.br/portalservidor/retratoFuncional"

def abrir_retrato(driver, wait) -> Optional[str]:
    """Carrega a tela do Retrato Funcional do zero (dados atualizados) e devolve o vínculo mostrado nela."""
    carregar_pagina_com_retry(driver, URL_RETRATO)
    wait.until(EC.presence_of_element_located((By.XPATH, "//*[contains(text(), 'Data nomeação')]")))
    time.sleep(2)  # ponytail: margem fixa p/ os campos terminarem de preencher
    m = re.search(r'Vínculo:\s*(\d+)', driver.find_element(By.TAG_NAME, "body").text)
    return m.group(1).zfill(2) if m else None

def imprimir_pdf(driver, caminho_pdf) -> None:
    """Ctrl+P silencioso: salva a página atual em PDF A4, sem abrir a janela de impressão."""
    opcoes = PrintOptions()
    opcoes.background = True
    opcoes.page_width, opcoes.page_height = 21.0, 29.7  # A4 (cm), igual ao Ctrl+P
    os.makedirs(os.path.dirname(caminho_pdf), exist_ok=True)
    # Grava em .tmp e renomeia: se o PC desligar no meio, não fica PDF pela metade contando como "já salvo"
    with open(caminho_pdf + ".tmp", "wb") as f:
        f.write(base64.b64decode(driver.print_page(opcoes)))
    os.replace(caminho_pdf + ".tmp", caminho_pdf)
    logging.info(f"Salvo com sucesso: {os.path.basename(caminho_pdf)}")

def trocar_vinculo(driver, wait, escolher) -> Optional[str]:
    """Abre o diálogo de vínculos e seleciona o 1º cujo número atende escolher(numero).
    Retorna o número escolhido, ou None se nenhum serviu ou o diálogo falhou."""
    try:
        driver.set_window_size(1100, 800)
        clicar_elemento(driver, (By.XPATH, "//*[contains(text(), 'Vínculo')]"), wait)
        clicar_elemento(driver, (By.XPATH, "//html/body/div[1]/div[3]/div[2]/div[2]/ul/li[2]/button/span"), wait)
        wait.until(EC.visibility_of_element_located((By.XPATH, "//div[@role='dialog']//table/tbody")))

        for l in driver.find_elements(By.XPATH, "//div[@role='dialog']//table/tbody/tr"):
            numero = l.find_element(By.XPATH, ".//td[3]").text.strip().zfill(2)
            if escolher(numero):
                driver.execute_script("arguments[0].click();", l.find_element(By.XPATH, ".//td[1]//div[contains(@class, 'p-radiobutton-box')]"))
                clicar_elemento(driver, (By.XPATH, "/html/body/div[1]/div[3]/div[3]/div[2]/div/div[3]/button[1]/span[2]"), wait)
                time.sleep(3)
                return numero
        return None
    except: return None

def baixar_retratos(driver, wait, base_dir, nome_completo, vinculos) -> int:
    """2ª etapa, depois dos holerites: salva o Retrato Funcional dos vínculos que ainda não têm. Retorna nº de erros.
    Vínculo com problema é tentado 2 vezes e depois pulado, sem impedir os demais."""
    faltando = {v for v in vinculos if not ja_salvo(base_dir, nome_completo, PASTA_RETRATOS, f"{v}.pdf")}
    logging.info(f"Retratos de {nome_completo}: {len(vinculos) - len(faltando)}/{len(vinculos)} já salvos, faltam {len(faltando)}.")
    falhas = {}  # vínculo -> tentativas que deram erro
    alvo = None  # vínculo para o qual acabou de trocar (no começo: onde os holerites terminaram)
    for _ in range(2 * len(faltando) + 1):  # limite de voltas: nunca fica em loop
        if not faltando or shutdown_event.is_set(): break
        try:
            vinculo = abrir_retrato(driver, wait)
            if vinculo in faltando:
                imprimir_pdf(driver, os.path.join(base_dir, nome_completo, PASTA_RETRATOS, f"{vinculo}.pdf"))
                faltando.discard(vinculo)
            elif alvo:
                logging.warning(f"Retrato ({nome_completo}): pedi o vínculo {alvo}, a tela mostrou {vinculo}.")
                falhas[alvo] = falhas.get(alvo, 0) + 1
        except Exception as e:
            motivo = "a tela do Retrato não carregou em 30s" if isinstance(e, TimeoutException) else str(e).splitlines()[0]
            logging.error(f"Erro no Retrato do vínculo {alvo or 'atual'} ({nome_completo}): {motivo}")
            if alvo: falhas[alvo] = falhas.get(alvo, 0) + 1

        pendentes = {v for v in faltando if falhas.get(v, 0) < 2}
        if not pendentes: break
        alvo = trocar_vinculo(driver, wait, lambda v: v in pendentes)
        if not alvo:
            logging.error(f"Não foi possível trocar de vínculo nos retratos de {nome_completo}.")
            break
    if faltando and not shutdown_event.is_set():
        logging.error(f"Retratos não salvos de {nome_completo}: vínculo(s) {', '.join(sorted(faltando))}.")
    return len(faltando)

def processar_login_worker(cred, pasta_dia, max_tentativas_login: int = 3) -> Optional[Tuple[str, int]]:
    """Um navegador por cliente: 1º baixa os holerites de todos os vínculos, depois os retratos funcionais.
    Salva em pasta_dia/<CLIENTE> (ou onde o cliente ficou incompleto). Retorna (pasta do cliente, erros) se terminou, senão None."""
    if shutdown_event.is_set(): return
    
    login = cred["login"]
    password = cred["password"]
    thread_name = threading.current_thread().name
    
    # Delay inicial escalonado para evitar requisições simultâneas em massa de múltiplos workers
    time.sleep(random.uniform(0.3, 1.8))

    for tentativa in range(1, max_tentativas_login + 1):
        if shutdown_event.is_set(): return
        
        os.makedirs(pasta_dia, exist_ok=True)
        temp_dir = os.path.join(pasta_dia, f"TEMP_{login}_{thread_name}_{tentativa}")
        if os.path.exists(temp_dir):
            try: shutil.rmtree(temp_dir)
            except: pass
        os.makedirs(temp_dir, exist_ok=True)

        nome_completo = f"Cliente_{login}"

        try:
            with WebDriverContext(temp_dir) as driver:
                driver.set_page_load_timeout(45)
                wait = WebDriverWait(driver, 30)
                driver.set_window_size(1100, 900)
                driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": ANULA_PRINT})

                # Carrega a página com retry em caso de instabilidade de rede
                carregar_pagina_com_retry(driver, "https://servicos.seplag.mt.gov.br/portalservidor/", max_tentativas=3)
                time.sleep(1)

                # Login
                try:
                    logging.info(f"Tentando login para CPF: {login} (Tentativa {tentativa}/{max_tentativas_login})...")
                    
                    # Caixa de diálogo de aviso inicial
                    try:
                        btn_dialog = WebDriverWait(driver, 1.5).until(
                            EC.element_to_be_clickable((By.XPATH, "/html/body/div[1]/div[3]/div[3]/div/div[3]/button"))
                        )
                        driver.execute_script("arguments[0].click();", btn_dialog)
                        time.sleep(0.3)
                    except Exception:
                        pass

                    wait.until(EC.element_to_be_clickable((By.ID, "login"))).send_keys(login)
                    wait.until(EC.element_to_be_clickable((By.ID, "senha"))).send_keys(password)
                    clicar_elemento(driver, (By.CSS_SELECTOR, ".bg1"), wait)
                    time.sleep(2)

                    try:
                        if driver.find_element(By.CLASS_NAME, "ui-messages-error").is_displayed():
                            logging.error(f"Credenciais inválidas para CPF: {login}")
                            with logins_falhos_lock:
                                if cred not in logins_falhos:
                                    logins_falhos.append(cred)
                            return
                    except: pass
                except Exception as e_login:
                    msg_l = str(e_login)
                    if any(net_err in msg_l for net_err in ["ERR_CONNECTION_RESET", "net::ERR", "Timeout", "WebDriverException"]):
                        raise e_login
                    else:
                        logging.error(f"Falha de autenticação para: {login}: {e_login}")
                        with logins_falhos_lock:
                            if cred not in logins_falhos:
                                logins_falhos.append(cred)
                        return

                # --- ACESSO AUTOMÁTICO AO MENU HOLERITE ---
                logging.info(f"Acessando menu Holerite automaticamente para {login}...")
                clicou_holerite = False
                locators_holerite = [
                    (By.XPATH, "//a[contains(@href, '/portalservidor/holerite')]"),
                    (By.XPATH, "//a[contains(@href, 'holerite')]"),
                    (By.XPATH, "//p[contains(@class, 'summary-box-title') and contains(text(), 'Holerite')]/ancestor::a"),
                    (By.XPATH, "//*[contains(@class, 'summary-box') and .//*[contains(text(), 'Holerite')]]"),
                    (By.PARTIAL_LINK_TEXT, "Holerite"),
                    (By.XPATH, "//a[contains(., 'Holerite')]")
                ]

                for loc in locators_holerite:
                    try:
                        el = WebDriverWait(driver, 8).until(EC.element_to_be_clickable(loc))
                        driver.execute_script("arguments[0].scrollIntoView({behavior: 'auto', block: 'center'});", el)
                        time.sleep(0.4)
                        driver.execute_script("arguments[0].click();", el)
                        clicou_holerite = True
                        break
                    except Exception:
                        continue

                if not clicou_holerite:
                    try:
                        clicou_js = driver.execute_script("""
                            var link = document.querySelector('a[href*="holerite"]');
                            if (link) { link.click(); return true; }
                            return false;
                        """)
                        if clicou_js:
                            clicou_holerite = True
                    except Exception:
                        pass

                if not clicou_holerite:
                    logging.warning(f"Não foi possível clicar automaticamente em [Holerite] para {login}. Aguardando ação manual...")
                    messagebox.showinfo(
                        "Ação Necessária",
                        f"Navegador do Login: {login}\n\n1. No navegador, clique em [Holerite].\n2. Quando a tela carregar, clique OK aqui."
                    )
                else:
                    logging.info(f"Tela de Holerite acessada com sucesso para {login}.")
                    time.sleep(2)
                
                if shutdown_event.is_set(): return
                
                nome_completo = obter_nome_cliente(wait, login)
                base_cli = pasta_do_cliente(pasta_dia, nome_completo)
                path_cli = os.path.join(base_cli, nome_completo)
                if base_cli != pasta_dia:
                    logging.info(f"{nome_completo}: continuando na pasta onde ficou incompleto: {path_cli}")

                try:
                    os.makedirs(path_cli, exist_ok=True)
                    with open(os.path.join(path_cli, f"{nome_completo}.txt"), "w") as f:
                        f.write(f"Login: {login}\nSenha: {password}\n")
                except: pass

                logging.info(f"Iniciando varredura de holerites: {nome_completo}")

                vinculos_processados = set()
                erros = 0
                checklist = {}
                while not shutdown_event.is_set():
                    vinculo = obter_vinculo(wait)
                    if not vinculo or vinculo in vinculos_processados: break

                    logging.info(f"[holerite] Processando Vínculo {vinculo} ({nome_completo})")
                    vinculos_processados.add(vinculo)

                    holerites = []
                    tentativas_dropdown = 0
                    while tentativas_dropdown < 2:
                        if shutdown_event.is_set(): return
                        clicar_elemento(driver, (By.XPATH, "//div[contains(@class, 'p-dropdown-trigger')]"), wait)
                        time.sleep(1)
                        try:
                            lb = wait.until(EC.visibility_of_element_located((By.XPATH, "//ul[@role='listbox']")))
                            opts = lb.find_elements(By.TAG_NAME, "li")
                            if not opts: break
                            for op in opts:
                                if op.text:
                                    d, desc, _ = extrair_data_desc(op.text)
                                    if d: holerites.append({"data": d, "descricao": desc, "texto_original": op.text})
                            if holerites: break
                        except:
                            tentativas_dropdown += 1
                            ActionChains(driver).send_keys(Keys.ESCAPE).perform()
                            time.sleep(1)

                    if tentativas_dropdown >= 2:
                        # Lista não abriu: conta como erro para a pasta não ir ao Drive como se estivesse completa
                        logging.error(f"Não foi possível ler a lista de holerites do Vínculo {vinculo} ({nome_completo}).")
                        erros += 1

                    if not holerites:
                        ActionChains(driver).send_keys(Keys.ESCAPE).perform()

                    holerites.sort(key=lambda x: (x['data'], x['texto_original']))
                    contagem = {}
                    for h in holerites: contagem[h['data'].strftime('%m%Y')] = contagem.get(h['data'].strftime('%m%Y'), 0) + 1

                    # Checklist: capta TODOS os nomes do vínculo e marca o que já está salvo (computador ou Drive)
                    dest_dir = os.path.join(path_cli, f"Vínculo {vinculo}")
                    nomes_usados = {}
                    for h in holerites:
                        h['nome_final'] = nome_holerite(vinculo, h, contagem, nomes_usados)
                        h['ok'] = ja_salvo(base_cli, nome_completo, f"Vínculo {vinculo}", h['nome_final'])
                    checklist[vinculo] = holerites
                    salvar_checklist(path_cli, checklist)
                    pendentes = [h for h in holerites if not h['ok']]
                    logging.info(f"Vínculo {vinculo}: {len(holerites) - len(pendentes)}/{len(holerites)} já salvos, faltam {len(pendentes)}.")

                    for h in pendentes:
                        if shutdown_event.is_set(): return

                        try:
                            xpath = f"//ul[@role='listbox']/li[normalize-space()='{h['texto_original']}']"
                            clicar_elemento(driver, (By.XPATH, xpath), wait)
                            time.sleep(1)

                            driver.set_window_size(600, 800)
                            clicar_elemento(driver, (By.XPATH, "/html/body/div[1]/div[3]/div[3]/div/div/div[2]/div/button/span[2]"), wait)

                            if renomear_e_mover_arquivo(temp_dir, dest_dir, h['nome_final']):
                                h['ok'] = True
                                salvar_checklist(path_cli, checklist)
                            else:
                                erros += 1

                            driver.execute_script("window.scrollTo(0, 0)")
                            clicar_elemento(driver, (By.XPATH, "//div[contains(@class, 'p-dropdown-trigger')]"), wait)
                        except:
                            erros += 1
                            ActionChains(driver).send_keys(Keys.ESCAPE).perform()

                    if not trocar_vinculo(driver, wait, lambda v: v not in vinculos_processados): break
                    clicar_elemento(driver, (By.PARTIAL_LINK_TEXT, "Holerite"), wait)
                    time.sleep(2)

                if shutdown_event.is_set(): return
                logging.info(f"Finalizado holerites de: {nome_completo}. Iniciando retratos funcionais...")

                erros += baixar_retratos(driver, wait, base_cli, nome_completo, vinculos_processados)
                if shutdown_event.is_set(): return
                logging.info(f"Finalizado processamento de: {nome_completo}")
                return path_cli, erros

        except Exception as e:
            msg_e = str(e)
            is_net = any(k in msg_e for k in ["ERR_CONNECTION_RESET", "net::ERR", "Timeout", "WebDriverException", "ConnectionResetError"])
            
            if tentativa < max_tentativas_login and is_net and not shutdown_event.is_set():
                tempo_espera = tentativa * 3
                logging.warning(f"Instabilidade de conexão/rede no processamento de {login} (Tentativa {tentativa}/{max_tentativas_login}): {msg_e[:120]}. Reiniciando navegador em {tempo_espera}s...")
                time.sleep(tempo_espera)
            else:
                logging.error(f"Erro crítico no processamento de {login}: {e}")
                with logins_falhos_lock:
                    if cred not in logins_falhos:
                        logins_falhos.append(cred)
                break
        finally:
            if os.path.exists(temp_dir):
                try: shutil.rmtree(temp_dir)
                except: pass

def processar_cliente(cred, pasta_dia, enviar_drive: bool = True):
    """Processa o cliente e, se holerites e retratos saíram sem erro, envia a pasta ao Drive (quando ativado)."""
    res = processar_login_worker(cred, pasta_dia)
    if not res or shutdown_event.is_set():
        return
    path_cli, erros = res
    nome_completo = os.path.basename(path_cli)
    if erros:
        logging.warning(f"{nome_completo}: {erros} erro(s) — pasta mantida no computador, não enviada ao Drive.")
        clientes_com_erro.append(nome_completo)
    elif enviar_drive:
        enviar_para_drive(path_cli)
    else:
        logging.info(f"{nome_completo}: concluído. Envio ao Drive desativado — pasta mantida em {path_cli}.")

def bytes_enviados() -> int:
    """Total de bytes que o PC já enviou pela rede (netstat -e, nativo do Windows)."""
    saida = subprocess.run(["netstat", "-e"], capture_output=True, text=True, errors="ignore",
                           creationflags=subprocess.CREATE_NO_WINDOW).stdout
    return int(next(l for l in saida.splitlines() if l.startswith("Bytes")).split()[-1])

def esperar_drive_sincronizar(cancelado: threading.Event, quieto_s: float = 180, limite_s: float = 7200,
                              intervalo: float = 30) -> None:
    """Espera o Google Drive terminar de subir os arquivos: envio pela rede parado por `quieto_s` seguidos.
    ponytail: mede o envio do PC todo (o Drive não informa quando terminou); se outro programa ficar
    enviando sem parar, para no `limite_s`."""
    limiar = 50 * 1024  # bytes/s: abaixo disso a rede é considerada parada
    inicio = quieto_desde = time.time()
    anterior = bytes_enviados()
    while time.time() - inicio < limite_s:
        if cancelado.wait(intervalo): return
        atual = bytes_enviados()
        taxa = (atual - anterior) / intervalo
        anterior = atual
        if taxa > limiar:
            quieto_desde = time.time()
            logging.info(f"Drive ainda enviando ({taxa / 1024:.0f} KB/s)...")
        if time.time() - quieto_desde >= quieto_s:
            return
    logging.warning("Limite de espera do Drive atingido; seguindo para o desligamento.")

# ==============================================================================
# --- INTERFACE PROFISSIONAL COCKPIT (SPLIT-VIEW 2 COLUNAS) ---
# ==============================================================================

class HoleriteApp:
    def __init__(self, root: ctk.CTk):
        self.root = root
        self.root.title("SEPLAG MT - Robô de Holerites Pro v2.5")
        self.root.geometry("1140x740")
        self.root.minsize(1020, 680)

        # Estado da Aplicação
        self.credentials_list: List[Dict[str, str]] = []
        self.password_visible: bool = False
        self.total_sucessos: int = 0
        self.total_downloads_feitos: int = 0
        self.enviar_drive: bool = True

        # Cores e Estilos
        self.color_accent = "#10b981"       # Esmeralda moderno
        self.color_accent_hover = "#059669"
        self.color_danger = "#e11d48"       # Rose/Carmesim moderno
        self.color_danger_hover = "#be123c"

        # Configurar Grid Principal: TopBar (row 0), Body Split (row 1)
        self.root.grid_columnconfigure(0, weight=0) # Sidebar esquerda (fixa ~430px)
        self.root.grid_columnconfigure(1, weight=1) # Dashboard direita (expansível)
        self.root.grid_rowconfigure(0, weight=0)    # Topbar
        self.root.grid_rowconfigure(1, weight=1)    # Corpo Principal

        self._build_topbar()
        self._build_sidebar()
        self._build_dashboard()
        self._setup_logging()

    # --------------------------------------------------------------------------
    # 1. BARRA SUPERIOR (HEADER)
    # --------------------------------------------------------------------------
    def _build_topbar(self):
        topbar = ctk.CTkFrame(self.root, height=56, corner_radius=0, fg_color=("#ffffff", "#0b101b"))
        topbar.grid(row=0, column=0, columnspan=2, sticky="ew")
        topbar.grid_columnconfigure(1, weight=1)

        # Brand / Logo
        brand_box = ctk.CTkFrame(topbar, fg_color="transparent")
        brand_box.grid(row=0, column=0, padx=(18, 10), pady=8, sticky="w")

        lbl_badge_icon = ctk.CTkLabel(
            brand_box,
            text="BOT",
            font=ctk.CTkFont(size=10, weight="bold"),
            fg_color=("#10b981", "#10b981"),
            text_color="#ffffff",
            corner_radius=4,
            padx=6,
            pady=2
        )
        lbl_badge_icon.pack(side="left", padx=(0, 8))

        lbl_title = ctk.CTkLabel(
            brand_box,
            text="SEPLAG MT",
            font=ctk.CTkFont(size=16, weight="bold")
        )
        lbl_title.pack(side="left")

        lbl_version = ctk.CTkLabel(
            brand_box,
            text="AUTOMAÇÃO PRO v2.5",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("gray50", "gray50")
        )
        lbl_version.pack(side="left", padx=(8, 0))

        # Status & Toggle Tema
        controls_box = ctk.CTkFrame(topbar, fg_color="transparent")
        controls_box.grid(row=0, column=2, padx=18, pady=8, sticky="e")

        self.badge_status = ctk.CTkLabel(
            controls_box,
            text="● AGUARDANDO COMANDOS",
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=("#e6fcf5", "#064e3b"),
            text_color=("#059669", "#34d399"),
            corner_radius=12,
            padx=12,
            pady=4
        )
        self.badge_status.pack(side="left", padx=(0, 14))

        self.theme_switch = ctk.CTkSwitch(
            controls_box,
            text="Modo Escuro",
            command=self.toggle_theme,
            font=ctk.CTkFont(size=12)
        )
        self.theme_switch.select()
        self.theme_switch.pack(side="left")

    # --------------------------------------------------------------------------
    # 2. COLUNA ESQUERDA (PAINEL DE CONTROLE / SIDEBAR)
    # --------------------------------------------------------------------------
    def _build_sidebar(self):
        sidebar = ctk.CTkFrame(self.root, width=430, corner_radius=0, fg_color=("#f8fafc", "#0f172a"))
        sidebar.grid(row=1, column=0, sticky="nsew", padx=0, pady=0)
        sidebar.grid_propagate(False)
        sidebar.grid_columnconfigure(0, weight=1)
        sidebar.grid_rowconfigure(2, weight=1) # Lista de credenciais expande

        # --- SEÇÃO A: CONFIGURAÇÕES BÁSICAS ---
        card_cfg = ctk.CTkFrame(sidebar, corner_radius=10, fg_color=("#ffffff", "#1e293b"))
        card_cfg.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 8))
        card_cfg.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            card_cfg,
            text="CONFIGURAÇÕES DE EXECUÇÃO",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("gray50", "gray40")
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 4))

        # Pasta de Destino
        dir_box = ctk.CTkFrame(card_cfg, fg_color="transparent")
        dir_box.grid(row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(2, 8))
        dir_box.grid_columnconfigure(0, weight=1)

        default_dest = os.path.join(os.path.expanduser("~"), "Desktop", "Holerites")
        self.entry_dir = ctk.CTkEntry(dir_box, height=32, font=ctk.CTkFont(size=11))
        self.entry_dir.insert(0, default_dest)
        self.entry_dir.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        btn_dir = ctk.CTkButton(
            dir_box,
            text="Alterar",
            width=70,
            height=32,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self.selecionar_pasta
        )
        btn_dir.grid(row=0, column=1)

        # Navegadores Simultâneos (Segmented)
        workers_box = ctk.CTkFrame(card_cfg, fg_color="transparent")
        workers_box.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 10))

        ctk.CTkLabel(
            workers_box,
            text="Navegadores em paralelo:",
            font=ctk.CTkFont(size=11)
        ).pack(side="left", padx=(0, 10))

        self.seg_workers = ctk.CTkSegmentedButton(
            workers_box,
            values=["1x", "2x", "3x", "5x", "8x"],
            height=28,
            font=ctk.CTkFont(size=11, weight="bold")
        )
        self.seg_workers.set("3x")
        self.seg_workers.pack(side="right")

        # --- SEÇÃO B: ENTRADA DE CREDENCIAIS (ABAS: INDIVIDUAL OU EM MASSA) ---
        self.tab_creds = ctk.CTkTabview(sidebar, corner_radius=10, height=160, fg_color=("#ffffff", "#1e293b"))
        self.tab_creds.grid(row=1, column=0, sticky="ew", padx=14, pady=4)
        
        tab_indiv = self.tab_creds.add("Cadastro Individual")
        tab_bulk = self.tab_creds.add("Colar em Massa")

        # Aba 1: Individual
        row_indiv = ctk.CTkFrame(tab_indiv, fg_color="transparent")
        row_indiv.pack(fill="x", pady=(2, 6))

        self.entry_login = ctk.CTkEntry(row_indiv, placeholder_text="CPF / Login", height=32, font=ctk.CTkFont(size=12))
        self.entry_login.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.entry_pass = ctk.CTkEntry(row_indiv, placeholder_text="Senha", show="*", height=32, font=ctk.CTkFont(size=12))
        self.entry_pass.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_eye = ctk.CTkButton(
            row_indiv,
            text="Ver",
            width=46,
            height=32,
            font=ctk.CTkFont(size=11),
            fg_color="transparent",
            border_width=1,
            border_color=("gray70", "gray50"),
            command=self.toggle_pass_visibility
        )
        self.btn_eye.pack(side="left")

        btn_add_one = ctk.CTkButton(
            tab_indiv,
            text="+ Adicionar à Fila de Execução",
            height=32,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=self.color_accent,
            hover_color=self.color_accent_hover,
            command=self.add_single_credential
        )
        btn_add_one.pack(fill="x")

        # Aba 2: Em Massa (Colar vários)
        self.txt_bulk = ctk.CTkTextbox(tab_bulk, height=54, font=ctk.CTkFont(family="Consolas", size=11))
        self.txt_bulk.pack(fill="both", expand=True, pady=(0, 4))
        self.txt_bulk.insert("1.0", "# Cole aqui no formato:\n00011122233;senha123\n44455566677;senha456")

        btn_add_bulk = ctk.CTkButton(
            tab_bulk,
            text="Processar e Adicionar Todos em Lote",
            height=28,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=("#2563eb", "#3b82f6"),
            command=self.add_bulk_credentials
        )
        btn_add_bulk.pack(fill="x")

        # --- SEÇÃO C: LISTA DE SERVIDORES NA FILA ---
        list_header = ctk.CTkFrame(sidebar, fg_color="transparent")
        list_header.grid(row=2, column=0, sticky="new", padx=16, pady=(8, 4))

        self.lbl_list_count = ctk.CTkLabel(
            list_header,
            text="SERVIDORES NA FILA: 0",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("gray50", "gray40")
        )
        self.lbl_list_count.pack(side="left")

        btn_clear_list = ctk.CTkButton(
            list_header,
            text="Limpar Fila",
            width=70,
            height=22,
            font=ctk.CTkFont(size=10),
            fg_color="transparent",
            text_color=("gray40", "gray60"),
            hover_color=("#ffe4e6", "#4c0519"),
            command=self.clear_credentials
        )
        btn_clear_list.pack(side="right")

        self.scroll_creds = ctk.CTkScrollableFrame(
            sidebar,
            corner_radius=8,
            fg_color=("#ffffff", "#1e293b")
        )
        self.scroll_creds.grid(row=3, column=0, sticky="nsew", padx=14, pady=(0, 10))
        self._render_credentials_list()

        # --- SEÇÃO D: BOTÕES DE DISPARO DA SIDEBAR ---
        actions_box = ctk.CTkFrame(sidebar, fg_color="transparent")
        actions_box.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 14))

        self.chk_drive = ctk.CTkCheckBox(
            actions_box,
            text="Enviar para o Drive (e copiar para CONCLUIDOS) ao terminar cada cliente",
            font=ctk.CTkFont(size=11)
        )
        self.chk_drive.select()
        self.chk_drive.pack(anchor="w", pady=(0, 6))

        self.chk_desligar = ctk.CTkCheckBox(
            actions_box,
            text="Desligar o PC ao terminar (depois de sincronizar o Drive)",
            font=ctk.CTkFont(size=11)
        )
        self.chk_desligar.pack(anchor="w", pady=(0, 8))

        self.btn_iniciar = ctk.CTkButton(
            actions_box,
            text="▶  INICIAR DOWNLOADS",
            height=44,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=self.color_accent,
            hover_color=self.color_accent_hover,
            command=self.start_thread
        )
        self.btn_iniciar.pack(fill="x", pady=(0, 6))

        self.btn_parar = ctk.CTkButton(
            actions_box,
            text="■  PARAR EXECUÇÃO",
            height=34,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="transparent",
            border_width=1,
            border_color=self.color_danger,
            text_color=self.color_danger,
            hover_color=("#ffe4e6", "#4c0519"),
            state="disabled",
            command=self.stop_process
        )
        self.btn_parar.pack(fill="x")

    # --------------------------------------------------------------------------
    # 3. COLUNA DIREITA (CENTRO DE OPERAÇÕES & LOGS)
    # --------------------------------------------------------------------------
    def _build_dashboard(self):
        dashboard = ctk.CTkFrame(self.root, corner_radius=0, fg_color=("gray95", "#020617"))
        dashboard.grid(row=1, column=1, sticky="nsew", padx=0, pady=0)
        dashboard.grid_columnconfigure(0, weight=1)
        dashboard.grid_rowconfigure(2, weight=1) # O terminal expande e preenche a altura total

        # --- SEÇÃO 1: CARTÕES DE MÉTRICAS (KPIs) ---
        kpi_frame = ctk.CTkFrame(dashboard, fg_color="transparent")
        kpi_frame.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 10))
        kpi_frame.grid_columnconfigure((0, 1, 2, 3), weight=1)

        # Card 1: Total
        c1 = ctk.CTkFrame(kpi_frame, corner_radius=10, fg_color=("#ffffff", "#0f172a"))
        c1.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ctk.CTkLabel(c1, text="SERVIDORES", font=ctk.CTkFont(size=10, weight="bold"), text_color=("gray50", "gray40")).pack(pady=(10, 0))
        self.lbl_kpi_total = ctk.CTkLabel(c1, text="0", font=ctk.CTkFont(size=24, weight="bold"))
        self.lbl_kpi_total.pack(pady=(0, 10))

        # Card 2: Sucessos
        c2 = ctk.CTkFrame(kpi_frame, corner_radius=10, fg_color=("#ffffff", "#0f172a"))
        c2.grid(row=0, column=1, sticky="ew", padx=3)
        ctk.CTkLabel(c2, text="CONCLUÍDOS", font=ctk.CTkFont(size=10, weight="bold"), text_color=("gray50", "gray40")).pack(pady=(10, 0))
        self.lbl_kpi_success = ctk.CTkLabel(c2, text="0", font=ctk.CTkFont(size=24, weight="bold"), text_color=("#059669", "#10b981"))
        self.lbl_kpi_success.pack(pady=(0, 10))

        # Card 3: Falhas
        c3 = ctk.CTkFrame(kpi_frame, corner_radius=10, fg_color=("#ffffff", "#0f172a"))
        c3.grid(row=0, column=2, sticky="ew", padx=3)
        ctk.CTkLabel(c3, text="FALHAS", font=ctk.CTkFont(size=10, weight="bold"), text_color=("gray50", "gray40")).pack(pady=(10, 0))
        self.lbl_kpi_fail = ctk.CTkLabel(c3, text="0", font=ctk.CTkFont(size=24, weight="bold"), text_color=("#e11d48", "#f43f5e"))
        self.lbl_kpi_fail.pack(pady=(0, 10))

        # Card 4: Taxa
        c4 = ctk.CTkFrame(kpi_frame, corner_radius=10, fg_color=("#ffffff", "#0f172a"))
        c4.grid(row=0, column=3, sticky="ew", padx=(6, 0))
        ctk.CTkLabel(c4, text="TAXA SUCESSO", font=ctk.CTkFont(size=10, weight="bold"), text_color=("gray50", "gray40")).pack(pady=(10, 0))
        self.lbl_kpi_rate = ctk.CTkLabel(c4, text="100%", font=ctk.CTkFont(size=24, weight="bold"), text_color=("#2563eb", "#60a5fa"))
        self.lbl_kpi_rate.pack(pady=(0, 10))

        # --- SEÇÃO 2: BARRA DE PROGRESSO COM STATUS DESCRITIVO ---
        prog_box = ctk.CTkFrame(dashboard, corner_radius=10, fg_color=("#ffffff", "#0f172a"))
        prog_box.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
        prog_box.grid_columnconfigure(0, weight=1)

        prog_top_row = ctk.CTkFrame(prog_box, fg_color="transparent")
        prog_top_row.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        prog_top_row.grid_columnconfigure(0, weight=1)

        self.lbl_prog_title = ctk.CTkLabel(
            prog_top_row,
            text="Progresso Geral: 0%",
            font=ctk.CTkFont(size=12, weight="bold")
        )
        self.lbl_prog_title.pack(side="left")

        self.lbl_prog_detail = ctk.CTkLabel(
            prog_top_row,
            text="Aguardando início",
            font=ctk.CTkFont(size=11),
            text_color=("gray50", "gray50")
        )
        self.lbl_prog_detail.pack(side="right")

        self.prog_bar = ctk.CTkProgressBar(prog_box, height=8, corner_radius=4, progress_color=self.color_accent)
        self.prog_bar.set(0)
        self.prog_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

        # --- SEÇÃO 3: TERMINAL DE LOGS PROFISSIONAL ---
        term_card = ctk.CTkFrame(dashboard, corner_radius=10, fg_color=("#ffffff", "#090d16"))
        term_card.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 14))
        term_card.grid_columnconfigure(0, weight=1)
        term_card.grid_rowconfigure(1, weight=1)

        # Header do Terminal
        term_header = ctk.CTkFrame(term_card, fg_color=("gray90", "#0e1422"), height=36, corner_radius=6)
        term_header.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))

        ctk.CTkLabel(
            term_header,
            text="● CONSOLE DE OPERAÇÕES EM TEMPO REAL",
            font=ctk.CTkFont(family="Consolas", size=11, weight="bold"),
            text_color=("#059669", "#34d399")
        ).pack(side="left", padx=10)

        btn_copy = ctk.CTkButton(
            term_header,
            text="Copiar Logs",
            width=80,
            height=24,
            font=ctk.CTkFont(size=10, weight="bold"),
            fg_color="transparent",
            border_width=1,
            border_color=("gray70", "gray60"),
            command=self.copy_logs_to_clipboard
        )
        btn_copy.pack(side="right", padx=(4, 8))

        btn_clear_term = ctk.CTkButton(
            term_header,
            text="Limpar",
            width=60,
            height=24,
            font=ctk.CTkFont(size=10),
            fg_color="transparent",
            text_color=("gray40", "gray60"),
            command=self.clear_logs
        )
        btn_clear_term.pack(side="right")

        # Caixa de Texto de Logs (Estilo Terminal escuro)
        self.txt_log = ctk.CTkTextbox(
            term_card,
            corner_radius=6,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color=("#f8fafc", "#050811"),
            text_color=("#0f172a", "#cbd5e1"),
            wrap="word"
        )
        self.txt_log.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self.txt_log.configure(state="disabled")

    # --------------------------------------------------------------------------
    # CONFIGURAÇÃO DE LOGS & HELPERS
    # --------------------------------------------------------------------------
    def _setup_logging(self):
        text_handler = TextHandler(self.txt_log)
        text_handler.setFormatter(logging.Formatter('[%(asctime)s] %(message)s', datefmt='%H:%M:%S'))
        logger = logging.getLogger()
        logger.setLevel(logging.INFO)
        if logger.hasHandlers():
            logger.handlers.clear()
        logger.addHandler(text_handler)
        logging.info("Sistema inicializado. Pronto para iniciar operações.")

    def toggle_theme(self):
        if self.theme_switch.get() == 1:
            ctk.set_appearance_mode("dark")
        else:
            ctk.set_appearance_mode("light")

    def toggle_pass_visibility(self):
        self.password_visible = not self.password_visible
        if self.password_visible:
            self.entry_pass.configure(show="")
            self.btn_eye.configure(text="Ocultar")
        else:
            self.entry_pass.configure(show="*")
            self.btn_eye.configure(text="Ver")

    def selecionar_pasta(self):
        path = filedialog.askdirectory()
        if path:
            self.entry_dir.delete(0, "end")
            self.entry_dir.insert(0, path)
            logging.info(f"Diretório alterado para: {path}")

    def add_single_credential(self):
        l = self.entry_login.get().strip()
        p = self.entry_pass.get().strip()
        if not l or not p:
            messagebox.showwarning("Atenção", "Preencha Login/CPF e Senha.")
            return

        self.credentials_list.append({"login": l, "password": p})
        self.entry_login.delete(0, "end")
        self.entry_pass.delete(0, "end")
        self._render_credentials_list()
        self._update_kpis()
        logging.info(f"Servidor adicionado: {l}")

    def add_bulk_credentials(self):
        conteudo = self.txt_bulk.get("1.0", "end").strip()
        linhas = conteudo.splitlines()
        adicionados = 0

        for linha in linhas:
            linha = linha.strip()
            if not linha or linha.startswith("#"):
                continue
            
            # Formatos aceitos: CPF;SENHA ou CPF,SENHA ou CPF TAB SENHA
            partes = re.split(r'[;,\t]', linha)
            if len(partes) >= 2:
                login = partes[0].strip()
                senha = partes[1].strip()
                if login and senha:
                    self.credentials_list.append({"login": login, "password": senha})
                    adicionados += 1

        if adicionados > 0:
            self._render_credentials_list()
            self._update_kpis()
            self.tab_creds.set("Cadastro Individual")
            logging.info(f"Importação em massa concluída: {adicionados} servidores cadastrados.")
            messagebox.showinfo("Sucesso", f"{adicionados} servidores foram adicionados com sucesso!")
        else:
            messagebox.showwarning("Aviso", "Nenhuma credencial válida encontrada no texto.\nUse o formato: CPF;SENHA em cada linha.")

    def remove_credential(self, index: int):
        if 0 <= index < len(self.credentials_list):
            removido = self.credentials_list.pop(index)
            self._render_credentials_list()
            self._update_kpis()
            logging.info(f"Servidor removido: {removido['login']}")

    def clear_credentials(self):
        if not self.credentials_list:
            return
        if messagebox.askyesno("Confirmar", "Deseja limpar todos os servidores da fila?"):
            self.credentials_list.clear()
            self._render_credentials_list()
            self._update_kpis()
            logging.info("Lista de servidores limpa.")

    def _render_credentials_list(self):
        for widget in self.scroll_creds.winfo_children():
            widget.destroy()

        total = len(self.credentials_list)
        self.lbl_list_count.configure(text=f"SERVIDORES NA FILA: {total}")

        if not self.credentials_list:
            lbl_empty = ctk.CTkLabel(
                self.scroll_creds,
                text="Nenhum servidor cadastrado.\nUse os campos acima para adicionar.",
                text_color=("gray50", "gray50"),
                font=ctk.CTkFont(size=11, slant="italic")
            )
            lbl_empty.pack(pady=24)
            return

        for idx, cred in enumerate(self.credentials_list):
            row = ctk.CTkFrame(self.scroll_creds, fg_color=("gray95", "#111827"), corner_radius=6)
            row.pack(fill="x", pady=2, padx=2)

            # Badge número
            ctk.CTkLabel(
                row,
                text=f"{idx+1:02d}",
                font=ctk.CTkFont(size=10, weight="bold"),
                text_color=("gray50", "gray40"),
                width=24
            ).pack(side="left", padx=(6, 2))

            # CPF
            ctk.CTkLabel(
                row,
                text=f"{cred['login']}",
                font=ctk.CTkFont(family="Consolas", size=11, weight="bold")
            ).pack(side="left", padx=4)

            # Senha oculta
            ctk.CTkLabel(
                row,
                text="••••••",
                font=ctk.CTkFont(size=10),
                text_color=("gray40", "gray60")
            ).pack(side="left", padx=4)

            # Botão excluir
            btn_del = ctk.CTkButton(
                row,
                text="✕",
                width=24,
                height=22,
                font=ctk.CTkFont(size=10, weight="bold"),
                fg_color="transparent",
                text_color=self.color_danger,
                hover_color=("#ffe4e6", "#4c0519"),
                command=lambda i=idx: self.remove_credential(i)
            )
            btn_del.pack(side="right", padx=6, pady=2)

    def _update_kpis(self):
        total = len(self.credentials_list)
        falhas = len(logins_falhos)
        sucessos = self.total_sucessos

        self.lbl_kpi_total.configure(text=str(total))
        self.lbl_kpi_success.configure(text=str(sucessos))
        self.lbl_kpi_fail.configure(text=str(falhas))

        total_proc = sucessos + falhas
        if total_proc > 0:
            rate = int((sucessos / total_proc) * 100)
            self.lbl_kpi_rate.configure(text=f"{rate}%")
        else:
            self.lbl_kpi_rate.configure(text="100%")

    def copy_logs_to_clipboard(self):
        try:
            texto = self.txt_log.get("1.0", "end")
            self.root.clipboard_clear()
            self.root.clipboard_append(texto)
            messagebox.showinfo("Copiado", "Logs copiados para a área de transferência!")
        except Exception as e:
            logging.error(f"Erro ao copiar logs: {e}")

    def clear_logs(self):
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")
        logging.info("Terminal limpo.")

    # --------------------------------------------------------------------------
    # CONTROLE DE EXECUÇÃO
    # --------------------------------------------------------------------------
    def stop_process(self):
        if messagebox.askyesno("Confirmar", "Deseja parar todos os downloads em andamento?"):
            logging.warning("Interrupção solicitada! Aguardando encerramento dos navegadores...")
            shutdown_event.set()
            self.badge_status.configure(
                text="■ INTERROMPENDO...",
                fg_color=("#ffe4e6", "#4c0519"),
                text_color=("#e11d48", "#f43f5e")
            )
            self.btn_iniciar.configure(state="normal")
            self.btn_parar.configure(state="disabled")

    def start_thread(self):
        base_dir = self.entry_dir.get().strip()
        raw_w = self.seg_workers.get().replace("x", "")
        try:
            max_w = int(raw_w)
        except ValueError:
            max_w = 3

        if not self.credentials_list:
            messagebox.showerror("Erro", "Adicione pelo menos uma credencial na lista antes de iniciar.")
            return

        shutdown_event.clear()
        self.total_sucessos = 0
        self.enviar_drive = bool(self.chk_drive.get())  # vale para a execução inteira
        logins_falhos.clear()
        clientes_com_erro.clear()
        self._update_kpis()

        # Atualizar Estado da UI
        self.btn_iniciar.configure(state="disabled")
        self.btn_parar.configure(state="normal")
        self.badge_status.configure(
            text="● EXECUTANDO DOWNLOADS",
            fg_color=("#dbeafe", "#172554"),
            text_color=("#2563eb", "#60a5fa")
        )
        self.prog_bar.set(0)
        self.lbl_prog_title.configure(text="Progresso Geral: 0%")
        self.lbl_prog_detail.configure(text=f"Processando com {max_w} instâncias ativas...")

        # Limpar Terminal
        self.clear_logs()

        t = threading.Thread(
            target=self.run_process,
            args=(list(self.credentials_list), base_dir, max_w, self.enviar_drive),
            daemon=True
        )
        t.start()

    def run_process(self, creds: List[Dict[str, str]], base_dir: str, max_workers: int, enviar_drive: bool):
        logging.info(f"Disparando automação com {max_workers} navegadores simultâneos...")
        pasta_dia = os.path.join(base_dir, datetime.now().strftime("%d-%m-%Y"))  # pasta do dia em que a execução começou
        logging.info(f"Diretório de salvamento: {pasta_dia}")
        logging.info("Envio ao Drive: ATIVADO" if enviar_drive else "Envio ao Drive: DESATIVADO (pastas ficam na pasta de destino)")

        total = len(creds)
        concluidos = 0

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(processar_cliente, c, pasta_dia, enviar_drive): c for c in creds}
            for future in as_completed(futures):
                concluidos += 1
                prog = concluidos / total if total > 0 else 1.0
                self.root.after(0, lambda p=prog, c=concluidos, t=total: self._on_progress_update(p, c, t))

        logging.info("TODAS AS TAREFAS FORAM PROCESSADAS.")
        if logins_falhos:
            logging.warning(f"Total de logins com falha: {len(logins_falhos)}")
        if clientes_com_erro:
            logging.warning(f"Ficaram no computador por erro (não foram ao Drive): {', '.join(clientes_com_erro)}. "
                            "Rode de novo: o robô só baixa o que falta.")

        self.root.after(0, self._on_process_finished)

    def _on_progress_update(self, progress: float, concluidos: int, total: int):
        self.prog_bar.set(progress)
        pct = int(progress * 100)
        self.lbl_prog_title.configure(text=f"Progresso Geral: {pct}%")
        self.lbl_prog_detail.configure(text=f"{concluidos} de {total} servidores finalizados")

        self.total_sucessos = max(0, concluidos - len(logins_falhos))
        self._update_kpis()

    def _on_process_finished(self):
        self.btn_iniciar.configure(state="normal")
        self.btn_parar.configure(state="disabled")

        if shutdown_event.is_set():
            self.badge_status.configure(
                text="■ INTERROMPIDO",
                fg_color=("#ffe4e6", "#4c0519"),
                text_color=("#e11d48", "#f43f5e")
            )
            self.lbl_prog_detail.configure(text="Execução parada pelo usuário.")
        else:
            self.badge_status.configure(
                text="✔ OPERAÇÃO CONCLUÍDA",
                fg_color=("#e6fcf5", "#064e3b"),
                text_color=("#059669", "#34d399")
            )
            if clientes_com_erro:
                self.lbl_prog_detail.configure(text=f"{len(clientes_com_erro)} cliente(s) com erro ficaram no computador.")
            else:
                self.lbl_prog_detail.configure(text="Todos os holerites foram verificados e salvos.")
            if self.chk_desligar.get():
                self._iniciar_desligamento()
            elif clientes_com_erro:
                messagebox.showwarning(
                    "Concluído com pendências",
                    f"{len(clientes_com_erro)} cliente(s) tiveram erro e NÃO foram enviados ao Drive "
                    f"(continuam na pasta de destino):\n\n" + "\n".join(clientes_com_erro) +
                    "\n\nO motivo está no log. Rode de novo esses clientes: o robô só baixa o que falta."
                )
            else:
                messagebox.showinfo("Concluído", "Processo finalizado com sucesso!\nVerifique os arquivos na pasta de destino.")

    # --------------------------------------------------------------------------
    # DESLIGAR O PC AO TERMINAR
    # --------------------------------------------------------------------------
    def _iniciar_desligamento(self):
        """Espera o Drive terminar de enviar e desliga o PC. Enquanto isso, PARAR vira CANCELAR DESLIGAMENTO."""
        self.desligar_cancelado = threading.Event()
        self.btn_iniciar.configure(state="disabled")
        self.btn_parar.configure(state="normal", text="■  CANCELAR DESLIGAMENTO", command=self.cancelar_desligamento)
        self.badge_status.configure(
            text="⏻ AGUARDANDO DRIVE P/ DESLIGAR",
            fg_color=("#dbeafe", "#172554"),
            text_color=("#2563eb", "#60a5fa")
        )
        threading.Thread(target=self._desligar_quando_sincronizar, args=(self.desligar_cancelado,), daemon=True).start()

    def _desligar_quando_sincronizar(self, cancelado: threading.Event):
        if self.enviar_drive:  # sem envio ao Drive não há o que esperar
            logging.info("Aguardando o Google Drive terminar de enviar os arquivos para desligar o PC...")
            try:
                esperar_drive_sincronizar(cancelado)
            except Exception as e:
                logging.error(f"Não foi possível acompanhar o envio do Drive ({e}). O PC NÃO será desligado.")
                self.root.after(0, self._restaurar_botoes)
                return
        if cancelado.is_set(): return

        subprocess.run(["shutdown", "/s", "/t", "60", "/c", "Robô de Holerites: tudo baixado e sincronizado com o Drive."],
                       creationflags=subprocess.CREATE_NO_WINDOW)
        if cancelado.is_set():  # cancelou no meio do agendamento
            subprocess.run(["shutdown", "/a"], creationflags=subprocess.CREATE_NO_WINDOW)
            return
        logging.warning("Drive sincronizado. O PC vai desligar em 60 segundos — clique em CANCELAR DESLIGAMENTO para impedir.")

    def cancelar_desligamento(self):
        self.desligar_cancelado.set()
        subprocess.run(["shutdown", "/a"], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)  # desfaz se já agendou
        logging.info("Desligamento cancelado.")
        self._restaurar_botoes()

    def _restaurar_botoes(self):
        self.btn_iniciar.configure(state="normal")
        self.btn_parar.configure(state="disabled", text="■  PARAR EXECUÇÃO", command=self.stop_process)
        self.badge_status.configure(
            text="✔ OPERAÇÃO CONCLUÍDA",
            fg_color=("#e6fcf5", "#064e3b"),
            text_color=("#059669", "#34d399")
        )

# ==============================================================================
# --- INICIALIZAÇÃO ---
# ==============================================================================

if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")

    root = ctk.CTk()
    app = HoleriteApp(root)
    root.mainloop()