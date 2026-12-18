"""Automação do portal da SEPLAG MT (Selenium): login, holerites e retratos funcionais.

Cada cliente roda num Chrome próprio, numa thread do ThreadPoolExecutor.
Parada: o botão PARAR liga `shutdown_event`; `checar_parada()` levanta `Interrompido` nos pontos
seguros e o `with Navegador(...)` fecha o Chrome no caminho de saída.
"""

import base64
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from tkinter import messagebox
from typing import Callable, Optional

import psutil
import urllib3
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.print_page_options import PrintOptions
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager

from core import (PASTA_RETRATOS, carregar_checklist, enviar_para_drive, extrair_data_desc, itens_mesano, ja_salvo,
                  nomear_holerites, pasta_do_cliente, resumo_erro, salvar_checklist, sanitizar_nome_pasta,
                  texto_lista, vinculo_completo)

# ==============================================================================
# PORTAL: URLs E SELETORES (se o site mudar de layout, é aqui que se ajusta)
# ==============================================================================

URL_PORTAL = "https://servicos.seplag.mt.gov.br/portalservidor/"
URL_RETRATO = "https://servicos.seplag.mt.gov.br/portalservidor/retratoFuncional"

XPATH_BTN_AVISO_INICIAL = "/html/body/div[1]/div[3]/div[3]/div/div[3]/button"
XPATH_NOME_CLIENTE = "/html/body/div[1]/div[3]/div[3]/div/div/div[1]/div/div/div/div/div/div[2]/p[1]"
XPATH_VINCULO = "//*[contains(text(), 'Vínculo')]"
XPATH_MENU_TROCAR_VINCULO = "//html/body/div[1]/div[3]/div[2]/div[2]/ul/li[2]/button/span"
XPATH_TABELA_VINCULOS = "//div[@role='dialog']//table/tbody"
XPATH_BTN_CONFIRMAR_VINCULO = "/html/body/div[1]/div[3]/div[3]/div[2]/div/div[3]/button[1]/span[2]"
XPATH_DROPDOWN = "//div[contains(@class, 'p-dropdown-trigger')]"
XPATH_LISTA = "//ul[@role='listbox']"
XPATH_BTN_IMPRIMIR_HOLERITE = "/html/body/div[1]/div[3]/div[3]/div/div/div[2]/div/button/span[2]"
XPATH_RETRATO_CARREGADO = "//*[contains(text(), 'Data nomeação')]"

# Do mais específico ao mais genérico: o portal já mudou esse menu algumas vezes
LOCATORS_MENU_HOLERITE = [
    (By.XPATH, "//a[contains(@href, '/portalservidor/holerite')]"),
    (By.XPATH, "//a[contains(@href, 'holerite')]"),
    (By.XPATH, "//p[contains(@class, 'summary-box-title') and contains(text(), 'Holerite')]/ancestor::a"),
    (By.XPATH, "//*[contains(@class, 'summary-box') and .//*[contains(text(), 'Holerite')]]"),
    (By.PARTIAL_LINK_TEXT, "Holerite"),
    (By.XPATH, "//a[contains(., 'Holerite')]"),
]

JS_ROLAR_ATE = "arguments[0].scrollIntoView({behavior: 'auto', block: 'center'});"
JS_CLICAR = "arguments[0].click();"
JS_CLICAR_LINK_HOLERITE = """
    var link = document.querySelector('a[href*="holerite"]');
    if (link) { link.click(); return true; }
    return false;
"""
# Anula window.print() para o modal cinza de impressão nunca abrir
JS_ANULA_PRINT = "window.print = function() {};"

# A tela de holerites é um app Angular que fala com a API do portal (/apiportalservidor/holerites...).
# Roda antes do app e só OBSERVA: guarda o token da sessão e a lista de meses que o app pediu (/holerites/mesano),
# para o robô pedir os PDFs direto, sem clicar mês a mês. Não altera nenhum pedido do app.
JS_ESCUTA_API = r"""
(() => {
  window.__api = [];
  const abrir = XMLHttpRequest.prototype.open, enviar = XMLHttpRequest.prototype.send,
        cabecalho = XMLHttpRequest.prototype.setRequestHeader;
  XMLHttpRequest.prototype.open = function (metodo, url) {
    this.__url = new URL(url, location.href).href;
    return abrir.apply(this, arguments);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
    if (k.toLowerCase() === 'authorization' && /^bearer /i.test(v)) window.__token = v;
    return cabecalho.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (corpo) {
    const url = this.__url || '';
    if (/\/apiportalservidor\/holerites\/mesano(\?|$)/.test(url)) {
      this.addEventListener('loadend', () => {
        let resposta = ''; try { resposta = this.responseText; } catch (e) {}
        window.__api.push({url, corpo: typeof corpo === 'string' ? corpo : '', status: this.status, resposta});
      });
    }
    return enviar.apply(this, arguments);
  };
})();
"""

# Vários holerites pela API AO MESMO TEMPO. Cada um = os mesmos 2 pedidos que o app faz: /holerites (traz a "ficha")
# e /holerites/pdf (PDF em base64). Usa o token mais recente da página: se o app renovar a sessão, o robô acompanha.
JS_PDFS_API = r"""
const [api, alvos, pronto] = [arguments[0], arguments[1], arguments[arguments.length - 1]];
const cab = {'Authorization': window.__token, 'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*'};
const pedir = async (url, corpo) => {
  const r = await fetch(url, {method: 'POST', headers: cab, body: JSON.stringify(corpo)});
  const t = await r.text();
  let j = t; try { j = JSON.parse(t); } catch (e) {}
  return {ok: r.ok, status: r.status, j};
};
const ficha = o => {
  if (o && typeof o === 'object') for (const [k, v] of Object.entries(o)) {
    if (k === 'ficha' && typeof v === 'number') return v;
    const r = ficha(v); if (r !== undefined) return r;
  }
};
const pdf64 = o => typeof o === 'string' ? (o.startsWith('JVBER') ? o : undefined)
                 : (o && typeof o === 'object') ? Object.values(o).map(pdf64).find(x => x) : undefined;
const um = async alvo => {
  const h = await pedir(api.url, {numFolha: alvo.numFolha, matricula: api.matricula, vinculo: api.vinculo,
                                  mesAno: alvo.mesAno, mesAnoString: alvo.mesAno, numPensionista: api.numPensionista});
  if (!h.ok) return {status: h.status, erro: '/holerites respondeu ' + h.status};
  const f = ficha(h.j);
  if (f === undefined) return {status: h.status, erro: 'a ficha do holerite não veio'};
  const p = await pedir(api.url + '/pdf', {matricula: api.matricula, vinculo: api.vinculo, mesAno: alvo.mesAno,
                                           numeroFicha: f, numPensionista: api.numPensionista});
  if (!p.ok) return {status: p.status, erro: '/holerites/pdf respondeu ' + p.status};
  const b64 = pdf64(p.j);
  return b64 ? {status: p.status, b64} : {status: p.status, erro: 'o PDF não veio na resposta'};
};
Promise.all(alvos.map(alvo => um(alvo).catch(e => ({status: 0, erro: String(e)})))).then(pronto);
"""

# Erros em que vale abrir um navegador novo e tentar de novo: rede instável, portal lento, Chrome travou/fechou
ERROS_TRANSITORIOS = (WebDriverException, ConnectionError, TimeoutError, urllib3.exceptions.HTTPError)

# Freio contra bloqueio do IP: o portal derruba as conexões quando recebe acessos demais.
# Valores somam TODOS os navegadores. Se o portal voltar a bloquear, aumente; se ficar lento demais, diminua.
INTERVALO_LOGIN_S = 10                    # entre um login e o próximo
INTERVALO_PORTAL_S = 2                    # entre páginas/holerites pedidos ao portal
INTERVALO_API_S = 1                       # entre holerites pedidos direto à API (2 pedidos leves, sem abrir página;
                                          # no teste de 11/11/2026 o portal aceitou 10 pedidos juntos)
PAUSAS_BLOQUEIO_S = (60, 180, 600, 1800)  # pausas seguidas ao detectar bloqueio; esgotou -> para a execução

# ==============================================================================
# ESTADO DA EXECUÇÃO (lido pela interface)
# ==============================================================================

shutdown_event = threading.Event()
logins_falhos: list[dict] = []
clientes_com_erro: list[str] = []  # pastas que ficaram no computador por erro (não foram ao Drive)
_falhas_lock = threading.Lock()
motivo_parada = ""  # preenchido quando o próprio robô para a execução (portal bloqueando)


class Interrompido(BaseException):
    """Parada pedida pelo usuário. É BaseException para atravessar os `except Exception` de recuperação
    (que só devem tratar erros do portal) e chegar direto em processar_cliente."""


def checar_parada() -> None:
    if shutdown_event.is_set():
        raise Interrompido


def preparar_execucao() -> None:
    """Zera o estado antes de um novo lote."""
    global motivo_parada, _pausa_ate, _nivel_pausa
    shutdown_event.clear()
    logins_falhos.clear()
    clientes_com_erro.clear()
    motivo_parada, _pausa_ate, _nivel_pausa = "", 0.0, 0


def registrar_falha(cred: dict) -> None:
    with _falhas_lock:
        if cred not in logins_falhos:
            logins_falhos.append(cred)


# Situação de cada cliente, por login (a interface web mostra numa tabela; a desktop não usa).
# status: fila, login, manual, holerites, retratos, drive, concluido, erro_senha, erro_parcial, erro, interrompido
clientes: dict[str, dict] = {}
_clientes_lock = threading.Lock()
contexto = threading.local()  # .login = cliente que ESTA thread está processando (para marcar() e o log de cada um)
EM_ANDAMENTO = ("login", "manual", "holerites", "retratos", "drive")
ZERADO = {"status": "fila", "vinculos": 0, "h_total": 0, "h_feitos": 0, "r_total": 0, "r_feitos": 0, "motivo": ""}


def novo_cliente(login: str) -> None:
    """Entra na lista (ou volta para a fila, se já estava), guardando o nome e a pasta já conhecidos."""
    with _clientes_lock:
        clientes.setdefault(login, {"nome": "", "pasta": ""}).update(ZERADO)


def marcar(login: Optional[str] = None, **campos) -> None:
    """Atualiza a situação do cliente desta thread (ou de `login`)."""
    with _clientes_lock:
        c = clientes.get(login or getattr(contexto, "login", None))
        if c is not None:
            c.update(campos)


def somar(**campos: int) -> None:
    """Soma nos contadores do cliente desta thread (holerites/retratos feitos, vínculos...)."""
    with _clientes_lock:
        c = clientes.get(getattr(contexto, "login", None))
        if c is not None:
            for k, v in campos.items():
                c[k] = c.get(k, 0) + v


# ==============================================================================
# FREIO DO PORTAL (evita bloqueio do IP por excesso de acessos)
# ==============================================================================

_portal_lock = threading.Lock()
_pausa_ate = 0.0  # time.monotonic() até quando TODOS os navegadores ficam parados
_nivel_pausa = 0  # próximo degrau de PAUSAS_BLOQUEIO_S


class Ritmo:
    """Fila única para o portal, somando todos os navegadores: no máximo 1 passagem a cada `intervalo` s,
    e ninguém passa enquanto houver pausa por bloqueio."""

    def __init__(self, intervalo: float):
        self.intervalo = intervalo
        self._proxima = 0.0

    def aguardar(self) -> None:
        while True:
            checar_parada()
            with _portal_lock:
                agora = time.monotonic()
                vez = max(self._proxima, _pausa_ate)
                if vez <= agora:
                    self._proxima = agora + self.intervalo
                    return
            shutdown_event.wait(vez - agora)  # como sleep, mas acorda na hora se o usuário parar


RITMO_LOGIN = Ritmo(INTERVALO_LOGIN_S)
RITMO_PORTAL = Ritmo(INTERVALO_PORTAL_S)
RITMO_API = Ritmo(INTERVALO_API_S)

# Holerites pedidos à API ao mesmo tempo (executar_lote grava; a interface web deixa escolher).
# ponytail: um lote por vez no portal, somando TODOS os navegadores: "5 de uma vez" = no máximo 5 no portal,
# não 5 x navegadores. Se o portal aguentar mais, solte a trava (_lote_api) antes de subir o número.
holerites_por_vez = 1  # 0 = todos os que faltam no vínculo, num pedido só (2 x N pedidos juntos: o maior risco de bloqueio)
_lote_api = threading.Lock()


def pausar_portal(motivo: str) -> None:
    """Conexão recusada/derrubada = provável bloqueio do IP. Segura TODOS os navegadores pelo próximo degrau
    de PAUSAS_BLOQUEIO_S. Esgotada a escada, para a execução: o que faltou fica para a próxima (retomada)."""
    global motivo_parada, _pausa_ate, _nivel_pausa
    with _portal_lock:
        agora = time.monotonic()
        if agora < _pausa_ate or shutdown_event.is_set():
            return  # outro navegador já pausou por este mesmo bloqueio
        desistir = _nivel_pausa == len(PAUSAS_BLOQUEIO_S)
        if desistir:
            motivo_parada = "Portal bloqueou o acesso. Rode de novo mais tarde: o robô continua de onde parou."
            shutdown_event.set()
        else:
            segundos = PAUSAS_BLOQUEIO_S[_nivel_pausa]
            _nivel_pausa += 1
            _pausa_ate = agora + segundos
    if desistir:
        logging.error(f"Portal continua bloqueando após {sum(PAUSAS_BLOQUEIO_S) // 60} min de pausas. "
                      "Execução parada; rode de novo mais tarde (ou em outra rede): o robô continua de onde parou.")
    else:
        logging.warning(f"Portal recusou a conexão ({motivo}): provável bloqueio por excesso de acessos. "
                        f"Pausando todos os navegadores por {segundos / 60:g} min...")


def portal_respondeu() -> None:
    """O portal voltou a atender: a próxima pausa recomeça do 1º degrau."""
    global _nivel_pausa
    with _portal_lock:
        _nivel_pausa = 0


# ==============================================================================
# NAVEGADOR
# ==============================================================================

# ponytail: o webdriver_manager grava um cache em disco; serializar evita workers escrevendo ao mesmo tempo
_chromedriver_lock = threading.Lock()


class Navegador:
    """`with Navegador(pasta) as driver:` abre um Chrome que baixa PDFs direto em `pasta` e,
    na saída (normal, erro ou parada), garante que nenhum chrome.exe/chromedriver.exe fica na RAM."""

    def __init__(self, pasta_download: str):
        self.pasta_download = pasta_download
        self.driver: Optional[webdriver.Chrome] = None

    def __enter__(self) -> webdriver.Chrome:
        opcoes = webdriver.ChromeOptions()
        opcoes.add_experimental_option("prefs", {
            "download.default_directory": self.pasta_download,
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "plugins.always_open_pdf_externally": True,
            "profile.default_content_settings.popups": 0,
        })
        for arg in ("--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage", "--ignore-certificate-errors",
                    "--allow-running-insecure-content", "--disable-blink-features=AutomationControlled",
                    "--remote-allow-origins=*"):
            opcoes.add_argument(arg)
        with _chromedriver_lock:
            caminho = ChromeDriverManager().install()
        # Se o Chrome não abrir, o próprio Selenium encerra o chromedriver antes de levantar o erro
        self.driver = webdriver.Chrome(service=Service(caminho), options=opcoes)
        return self.driver

    def __exit__(self, *exc) -> bool:
        if self.driver is None:
            return False
        # Anota a árvore de processos ANTES do quit(). Se o Chrome travou, o quit() engole o erro e só
        # mata o chromedriver: os chrome.exe filhos ficariam órfãos (fantasmas) sem como achá-los depois.
        try:
            raiz = psutil.Process(self.driver.service.process.pid)
            processos = [raiz] + raiz.children(recursive=True)
        except (psutil.Error, AttributeError):
            processos = []
        try:
            self.driver.quit()
        except Exception as e:
            logging.warning(f"Falha ao fechar o navegador ({resumo_erro(e)}); encerrando os processos à força.")
        for p in processos:
            try:
                p.kill()  # psutil confere se o PID ainda é o mesmo processo antes de matar
            except psutil.Error:
                pass  # já fechou normalmente
        self.driver = None
        return False


# ==============================================================================
# AÇÕES BÁSICAS NO PORTAL
# ==============================================================================

def carregar_pagina(driver, url: str, max_tentativas: int = 4) -> None:
    """driver.get no ritmo do freio, com novas tentativas: o portal derruba conexões (ERR_CONNECTION_RESET)
    quando recebe acessos demais, e cada falha pausa todos os navegadores."""
    for tentativa in range(1, max_tentativas + 1):
        RITMO_PORTAL.aguardar()
        try:
            driver.get(url)
            return
        except ERROS_TRANSITORIOS as e:
            logging.warning(f"Tentativa {tentativa}/{max_tentativas} de carregar portal falhou: {resumo_erro(e)}")
            pausar_portal(resumo_erro(e))
            if tentativa == max_tentativas:
                raise


def clicar_elemento(driver, locator, wait):
    """Clique normal; se algo cobrir o elemento, clica via JavaScript. Devolve o elemento ou None."""
    try:
        el = wait.until(EC.element_to_be_clickable(locator))
        driver.execute_script(JS_ROLAR_ATE, el)
        time.sleep(0.5)
        el.click()
        return el
    except WebDriverException:
        try:
            el = wait.until(EC.presence_of_element_located(locator))
            driver.execute_script(JS_CLICAR, el)
            return el
        except WebDriverException as e:
            logging.error(f"Falha clique {locator}: {resumo_erro(e)}")
            return None


def obter_nome_cliente(wait, login: str) -> str:
    """Nome do servidor no topo da tela (parte antes do ' - '), pronto para virar nome de pasta."""
    try:
        texto = wait.until(EC.visibility_of_element_located((By.XPATH, XPATH_NOME_CLIENTE))).text
    except WebDriverException:
        return f"Cliente_{login}"
    return sanitizar_nome_pasta(texto.split(" - ")[0]) or f"Cliente_{login}"


def obter_vinculo(wait) -> str:
    """Número do vínculo mostrado na tela com 2 dígitos ('Vínculo: 2' -> '02'); '01' se não achar."""
    try:
        texto = wait.until(EC.visibility_of_element_located((By.XPATH, XPATH_VINCULO))).text
    except WebDriverException:
        return "01"
    m = re.search(r"\d+", texto)
    return m.group(0).zfill(2) if m else "01"


def trocar_vinculo(driver, wait, escolher: Callable[[str], bool]) -> Optional[str]:
    """Abre o diálogo de vínculos e seleciona o 1º cujo número atende escolher(numero).
    Retorna o número escolhido, ou None se nenhum serviu ou o diálogo falhou."""
    try:
        driver.set_window_size(1100, 800)
        clicar_elemento(driver, (By.XPATH, XPATH_VINCULO), wait)
        clicar_elemento(driver, (By.XPATH, XPATH_MENU_TROCAR_VINCULO), wait)
        wait.until(EC.visibility_of_element_located((By.XPATH, XPATH_TABELA_VINCULOS)))

        for linha in driver.find_elements(By.XPATH, XPATH_TABELA_VINCULOS + "/tr"):
            numero = linha.find_element(By.XPATH, ".//td[3]").text.strip().zfill(2)
            if escolher(numero):
                radio = linha.find_element(By.XPATH, ".//td[1]//div[contains(@class, 'p-radiobutton-box')]")
                driver.execute_script(JS_CLICAR, radio)
                clicar_elemento(driver, (By.XPATH, XPATH_BTN_CONFIRMAR_VINCULO), wait)
                time.sleep(3)  # o portal recarrega os dados do vínculo escolhido
                return numero
        return None
    except WebDriverException:
        return None


# ==============================================================================
# DOWNLOADS
# ==============================================================================

def arquivo_estavel(caminho: str, timeout: float = 30) -> bool:
    """True quando o arquivo existe e o tamanho parou de mudar (download terminou de gravar)."""
    inicio = time.time()
    while time.time() - inicio < timeout:
        checar_parada()
        try:
            t1 = os.path.getsize(caminho)
            time.sleep(1)
            if t1 == os.path.getsize(caminho) and t1 > 0:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def salvar_download(temp_dir: str, dest_dir: str, nome_final: str) -> bool:
    """Espera o PDF baixado aparecer em temp_dir (até 60s) e move para dest_dir/nome_final."""
    os.makedirs(dest_dir, exist_ok=True)
    caminho_dest = os.path.join(dest_dir, nome_final)

    baixado = None
    inicio = time.time()
    while time.time() - inicio < 60:
        checar_parada()
        try:
            pdfs = [os.path.join(temp_dir, f) for f in os.listdir(temp_dir) if f.lower().endswith(".pdf")]
            if pdfs:
                recente = max(pdfs, key=os.path.getctime)
                if arquivo_estavel(recente, 5):
                    baixado = recente
                    break
        except OSError:
            pass  # arquivo renomeado/removido durante a leitura: tenta de novo
        time.sleep(1)

    if not baixado:
        logging.error(f"Timeout download: {nome_final}")
        return False

    if os.path.exists(caminho_dest):  # já existia: descarta o duplicado
        try:
            os.remove(baixado)
        except OSError:
            pass
        return True

    try:
        shutil.move(baixado, caminho_dest)
    except OSError as e:
        logging.error(f"Erro ao mover {os.path.basename(baixado)}: {e}")
        return False
    logging.info(f"Salvo com sucesso: {nome_final}")
    return True


def gravar_pdf(caminho_pdf: str, dados: bytes) -> None:
    os.makedirs(os.path.dirname(caminho_pdf), exist_ok=True)
    # Grava em .tmp e renomeia: se o PC desligar no meio, não fica PDF pela metade contando como "já salvo"
    with open(caminho_pdf + ".tmp", "wb") as f:
        f.write(dados)
    os.replace(caminho_pdf + ".tmp", caminho_pdf)
    logging.info(f"Salvo com sucesso: {os.path.basename(caminho_pdf)}")


def imprimir_pdf(driver, caminho_pdf: str) -> None:
    """Ctrl+P silencioso: salva a página atual em PDF A4, sem abrir a janela de impressão."""
    opcoes = PrintOptions()
    opcoes.background = True
    opcoes.page_width, opcoes.page_height = 21.0, 29.7  # A4 (cm), igual ao Ctrl+P
    gravar_pdf(caminho_pdf, base64.b64decode(driver.print_page(opcoes)))


def dados_api(driver, vinculo: str) -> Optional[dict]:
    """O que o app da tela pediu para montar a lista de meses DESTE vínculo, anotado por JS_ESCUTA_API.
    None = não deu para usar a API (o robô baixa pela tela, clicando, como antes)."""
    try:
        anotados = driver.execute_script("return window.__api || []") or []
    except WebDriverException:
        return None
    for p in reversed(anotados):  # o mais recente primeiro
        try:
            corpo, resposta = json.loads(p["corpo"]), json.loads(p["resposta"])
            mesmo_vinculo = int(corpo["vinculo"]) == int(vinculo)
        except (ValueError, TypeError, KeyError):
            continue
        # A lista de outro vínculo pode ter os mesmos meses: baixaria o holerite errado com o nome deste
        if p.get("status") == 200 and mesmo_vinculo and (itens := itens_mesano(resposta)):
            return {"url": p["url"].split("?")[0].removesuffix("/mesano"), "matricula": corpo.get("matricula"),
                    "vinculo": corpo["vinculo"], "numPensionista": corpo.get("numPensionista"), "itens": itens}
    return None


def baixar_pdfs_api(driver, api: dict, alvos: list[dict]) -> list[tuple[bytes, str, int]]:
    """Os holerites `alvos` pela API, todos ao mesmo tempo. Para cada um, na mesma ordem:
    (PDF, "", status) ou (b"", motivo, status); status 0 = o portal não respondeu."""
    driver.set_script_timeout(90 + 15 * len(alvos))
    base = {k: api[k] for k in ("url", "matricula", "vinculo", "numPensionista")}
    resultados = []
    for r in driver.execute_async_script(JS_PDFS_API, base, alvos) or []:
        dados = base64.b64decode(r["b64"]) if r.get("b64") else b""
        if dados.startswith(b"%PDF"):
            resultados.append((dados, "", r.get("status", 200)))
        else:
            resultados.append((b"", r.get("erro") or "a resposta não é um PDF", r.get("status", 0)))
    return resultados


# ==============================================================================
# ETAPAS DO CLIENTE: LOGIN -> HOLERITES -> RETRATOS
# ==============================================================================

def fazer_login(driver, wait, login: str, senha: str) -> bool:
    """Preenche CPF/senha e entra. False = o portal recusou as credenciais."""
    # Aviso que o portal às vezes mostra ao abrir
    try:
        aviso = WebDriverWait(driver, 2.5).until(EC.element_to_be_clickable((By.XPATH, XPATH_BTN_AVISO_INICIAL)))
        driver.execute_script(JS_CLICAR, aviso)
        time.sleep(0.3)
    except WebDriverException:
        pass

    wait.until(EC.element_to_be_clickable((By.ID, "login"))).send_keys(login)
    wait.until(EC.element_to_be_clickable((By.ID, "senha"))).send_keys(senha)
    clicar_elemento(driver, (By.CSS_SELECTOR, ".bg1"), wait)

    # Em vez de um sleep fixo: espera aparecer a mensagem de erro OU o formulário sumir (login aceito)
    try:
        WebDriverWait(driver, 10).until(EC.any_of(
            EC.visibility_of_element_located((By.CLASS_NAME, "ui-messages-error")),
            EC.invisibility_of_element_located((By.ID, "senha")),
        ))
    except TimeoutException:
        pass  # nenhum dos dois: segue, e a etapa seguinte decide
    try:
        return not driver.find_element(By.CLASS_NAME, "ui-messages-error").is_displayed()
    except WebDriverException:
        return True


def abrir_tela_holerites(driver, wait, login: str) -> None:
    """Entra no menu Holerite. Se nenhum seletor achar o link, pede para o usuário clicar manualmente."""
    logging.info(f"Acessando menu Holerite automaticamente para {login}...")
    try:
        # any_of devolve o 1º locator da lista que estiver clicável (uma espera só, em vez de 8s por locator)
        el = wait.until(EC.any_of(*(EC.element_to_be_clickable(loc) for loc in LOCATORS_MENU_HOLERITE)))
        driver.execute_script(JS_ROLAR_ATE, el)
        time.sleep(0.4)
        driver.execute_script(JS_CLICAR, el)
        clicou = True
    except WebDriverException:
        try:
            clicou = bool(driver.execute_script(JS_CLICAR_LINK_HOLERITE))
        except WebDriverException:
            clicou = False

    if clicou:
        logging.info(f"Tela de Holerite acessada com sucesso para {login}.")
        time.sleep(2)
    else:
        logging.warning(f"Não foi possível clicar automaticamente em [Holerite] para {login}. Aguardando ação manual...")
        marcar(status="manual")
        pedir_clique_manual(login)
        marcar(status="login")


def _clique_manual_tk(login: str) -> None:
    messagebox.showinfo(
        "Ação Necessária",
        f"Navegador do Login: {login}\n\n1. No navegador, clique em [Holerite].\n2. Quando a tela carregar, clique OK aqui."
    )


# Como avisar o usuário e esperar o clique manual em [Holerite]: a interface web troca por um botão na página
pedir_clique_manual: Callable[[str], None] = _clique_manual_tk


def ler_lista_holerites(driver, wait) -> tuple[list[dict], bool]:
    """Abre o dropdown de competências e lê os itens (2 tentativas).
    Retorna (holerites, leu_ok). Com itens, a lista fica ABERTA para o 1º clique."""
    for _ in range(2):
        checar_parada()
        clicar_elemento(driver, (By.XPATH, XPATH_DROPDOWN), wait)
        time.sleep(1)
        try:
            opcoes = wait.until(EC.visibility_of_element_located((By.XPATH, XPATH_LISTA))).find_elements(By.TAG_NAME, "li")
            if not opcoes:
                return [], True  # vínculo sem holerites
            holerites = []
            for op in opcoes:
                texto = op.text
                data, desc = extrair_data_desc(texto)
                if data:
                    holerites.append({"data": data, "descricao": desc, "texto_original": texto})
            if holerites:
                return holerites, True
        except WebDriverException:
            pass
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()
        time.sleep(1)
    return [], False


def selecionar_holerite(driver, wait, texto: str) -> bool:
    """Escolhe o item no dropdown (reabrindo a lista se ela fechou por um erro anterior).
    False = não conseguiu. Nesse caso NÃO se pode imprimir: sairia o holerite anterior com o nome deste."""
    try:
        WebDriverWait(driver, 2).until(EC.visibility_of_element_located((By.XPATH, XPATH_LISTA)))
    except TimeoutException:
        clicar_elemento(driver, (By.XPATH, XPATH_DROPDOWN), wait)
    item = (By.XPATH, f"{XPATH_LISTA}/li[normalize-space()='{texto}']")
    return clicar_elemento(driver, item, wait) is not None


def baixar_vinculo(driver, wait, temp_dir: str, base_cli: str, nome: str, vinculo: str, estado: dict) -> int:
    """Baixa os holerites que faltam do vínculo aberto na tela, anotando cada um no checklist. Retorna nº de erros."""
    path_cli = os.path.join(base_cli, nome)
    logging.info(f"[holerite] Processando Vínculo {vinculo} ({nome})")
    erros = 0

    holerites, leu = ler_lista_holerites(driver, wait)
    if not leu:
        # Lista não abriu: conta como erro para a pasta não ir ao Drive como se estivesse completa
        logging.error(f"Não foi possível ler a lista de holerites do Vínculo {vinculo} ({nome}).")
        erros += 1
    if not holerites:
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()

    # Checklist: capta TODOS os nomes do vínculo e marca o que já está salvo (computador ou Drive)
    nomear_holerites(vinculo, holerites)
    for h in holerites:
        h["ok"] = ja_salvo(base_cli, nome, f"Vínculo {vinculo}", h["nome_final"])
    # lido_em só quando a lista abriu: sem ele o vínculo nunca é pulado na retomada
    estado["holerites"][vinculo] = {"lido_em": datetime.now().isoformat(timespec="seconds") if leu else None,
                                    "itens": holerites}
    salvar_checklist(path_cli, estado)
    pendentes = [h for h in holerites if not h["ok"]]
    logging.info(f"Vínculo {vinculo}: {len(holerites) - len(pendentes)}/{len(holerites)} já salvos, faltam {len(pendentes)}.")
    somar(h_total=len(holerites), h_feitos=len(holerites) - len(pendentes))

    dest_dir = os.path.join(path_cli, f"Vínculo {vinculo}")
    # 1º pela API, em lotes (rápido); o que não der vai pela tela, clicando, como sempre.
    # O nome do arquivo sai da lista da tela nos dois casos (retomada e Drive continuam iguais).
    api = dados_api(driver, vinculo) if pendentes else None
    pela_api = [h for h in pendentes if api and texto_lista(h["texto_original"]) in api["itens"]]
    pela_tela = [h for h in pendentes if h not in pela_api]
    por_vez = holerites_por_vez or len(pela_api) or 1
    if pela_api:
        logging.info(f"Vínculo {vinculo}: {len(pela_api)} direto pela API do portal, {por_vez} de cada vez.")
    for i in range(0, len(pela_api), por_vez):
        lote = pela_api[i:i + por_vez]
        while not _lote_api.acquire(timeout=1):
            checar_parada()
        try:
            RITMO_API.aguardar()
            respostas = baixar_pdfs_api(driver, api, [api["itens"][texto_lista(h["texto_original"])] for h in lote])
        except Exception as e:  # navegador travou/demorou: o lote todo tenta pela tela
            respostas = [(b"", resumo_erro(e)[:120], -1)] * len(lote)
        finally:
            _lote_api.release()
        bloqueio = ""
        for h, (dados, motivo, status) in zip(lote, respostas):
            if dados:
                try:
                    gravar_pdf(os.path.join(dest_dir, h["nome_final"]), dados)
                    h["ok"] = True
                    somar(h_feitos=1)
                except OSError as e:
                    logging.error(f"Erro ao gravar {h['nome_final']} ({nome}): {e}")
                    erros += 1
            else:
                logging.warning(f"{h['nome_final']} pela API falhou ({motivo}); vai pela tela.")
                pela_tela.append(h)
                if status in (0, 429, 502, 503, 504):  # sem resposta / excesso de acessos: provável bloqueio
                    bloqueio = motivo
        salvar_checklist(path_cli, estado)
        if bloqueio:
            pausar_portal(bloqueio)  # uma pausa por lote, não uma por holerite
    pela_tela.sort(key=pendentes.index)
    if pela_tela:
        logging.info(f"Vínculo {vinculo}: {len(pela_tela)} pela tela (clicando).")

    for h in pela_tela:
        try:
            RITMO_PORTAL.aguardar()  # cada holerite = consulta + PDF gerado no portal
            if not selecionar_holerite(driver, wait, h["texto_original"]):
                logging.error(f"'{h['texto_original']}' não encontrado na lista ({nome}).")
                erros += 1
                continue
            time.sleep(1)
            driver.set_window_size(600, 800)
            clicar_elemento(driver, (By.XPATH, XPATH_BTN_IMPRIMIR_HOLERITE), wait)

            if salvar_download(temp_dir, dest_dir, h["nome_final"]):
                h["ok"] = True
                somar(h_feitos=1)
                salvar_checklist(path_cli, estado)
            else:
                erros += 1

            driver.execute_script("window.scrollTo(0, 0)")
            clicar_elemento(driver, (By.XPATH, XPATH_DROPDOWN), wait)  # reabre a lista para o próximo
        except Exception as e:
            logging.error(f"Erro no holerite {h['nome_final']} ({nome}): {resumo_erro(e)}")
            erros += 1
            ActionChains(driver).send_keys(Keys.ESCAPE).perform()
    return erros


def baixar_holerites(driver, wait, temp_dir: str, base_cli: str, nome: str, estado: dict) -> tuple[set, int]:
    """1ª etapa: percorre os vínculos baixando os holerites que faltam.
    Retomada: vínculo que o checklist dá como completo (vinculo_completo) é pulado sem abrir no portal;
    o robô vai direto aos que faltam. Retorna (todos os vínculos do cliente, nº de erros)."""
    completos = {v for v, info in estado["holerites"].items() if vinculo_completo(base_cli, nome, v, info)}
    if completos:
        logging.info(f"{nome}: vínculo(s) {', '.join(sorted(completos))} completo(s) no checklist; "
                     "indo direto ao que falta.")
    for v in completos:
        n = len(estado["holerites"][v]["itens"])
        somar(vinculos=1, h_total=n, h_feitos=n)
    vinculos, erros = set(), 0

    while True:
        checar_parada()
        vinculo = obter_vinculo(wait)
        if vinculo in vinculos:
            break
        vinculos.add(vinculo)
        if vinculo not in completos:
            somar(vinculos=1)
            erros += baixar_vinculo(driver, wait, temp_dir, base_cli, nome, vinculo, estado)

        if not trocar_vinculo(driver, wait, lambda v: v not in vinculos and v not in completos):
            break
        clicar_elemento(driver, (By.PARTIAL_LINK_TEXT, "Holerite"), wait)
        time.sleep(2)

    return vinculos | completos, erros


def abrir_retrato(driver, wait) -> Optional[str]:
    """Carrega a tela do Retrato Funcional do zero (dados atualizados) e devolve o vínculo mostrado nela."""
    carregar_pagina(driver, URL_RETRATO)
    wait.until(EC.presence_of_element_located((By.XPATH, XPATH_RETRATO_CARREGADO)))
    time.sleep(2)  # ponytail: margem fixa p/ os campos terminarem de preencher
    m = re.search(r"Vínculo:\s*(\d+)", driver.find_element(By.TAG_NAME, "body").text)
    return m.group(1).zfill(2) if m else None


def baixar_retratos(driver, wait, base_dir: str, nome: str, vinculos: set, estado: dict) -> int:
    """2ª etapa, depois dos holerites: salva o Retrato Funcional dos vínculos que ainda não têm. Retorna nº de erros.
    Vínculo com problema é tentado 2 vezes e depois pulado, sem impedir os demais."""
    path_cli = os.path.join(base_dir, nome)
    faltando = {v for v in vinculos if not ja_salvo(base_dir, nome, PASTA_RETRATOS, f"{v}.pdf")}
    estado["retratos"] = {v: v not in faltando for v in vinculos}
    salvar_checklist(path_cli, estado)
    logging.info(f"Retratos de {nome}: {len(vinculos) - len(faltando)}/{len(vinculos)} já salvos, faltam {len(faltando)}.")
    marcar(status="retratos", r_total=len(vinculos), r_feitos=len(vinculos) - len(faltando))
    falhas = Counter()  # vínculo -> tentativas que deram erro
    alvo = None  # vínculo para o qual acabou de trocar (no começo: onde os holerites terminaram)
    for _ in range(2 * len(faltando) + 1):  # limite de voltas: nunca fica em loop
        checar_parada()
        if not faltando:
            break
        try:
            vinculo = abrir_retrato(driver, wait)
            if vinculo in faltando:
                imprimir_pdf(driver, os.path.join(path_cli, PASTA_RETRATOS, f"{vinculo}.pdf"))
                faltando.discard(vinculo)
                somar(r_feitos=1)
                estado["retratos"][vinculo] = True
                salvar_checklist(path_cli, estado)
            elif alvo:
                logging.warning(f"Retrato ({nome}): pedi o vínculo {alvo}, a tela mostrou {vinculo}.")
                falhas[alvo] += 1
        except Exception as e:
            motivo = "a tela do Retrato não carregou em 30s" if isinstance(e, TimeoutException) else resumo_erro(e)
            logging.error(f"Erro no Retrato do vínculo {alvo or 'atual'} ({nome}): {motivo}")
            if alvo:
                falhas[alvo] += 1

        pendentes = {v for v in faltando if falhas[v] < 2}
        if not pendentes:
            break
        alvo = trocar_vinculo(driver, wait, lambda v: v in pendentes)
        if not alvo:
            logging.error(f"Não foi possível trocar de vínculo nos retratos de {nome}.")
            break
    if faltando and not shutdown_event.is_set():
        logging.error(f"Retratos não salvos de {nome}: vínculo(s) {', '.join(sorted(faltando))}.")
    return len(faltando)


def processar_login_worker(cred: dict, pasta_dia: str, max_tentativas_login: int = 3) -> Optional[tuple[str, int]]:
    """Um navegador por cliente: 1º baixa os holerites de todos os vínculos, depois os retratos funcionais.
    Salva em pasta_dia/<CLIENTE> (ou onde o cliente ficou incompleto).
    Retorna (pasta do cliente, erros) se terminou; None se login inválido ou erro crítico."""
    login, senha = cred["login"], cred["password"]

    for tentativa in range(1, max_tentativas_login + 1):
        RITMO_LOGIN.aguardar()  # logins espaçados: muitos seguidos (ainda mais com senha errada) bloqueiam o IP
        marcar(**{**ZERADO, "status": "login"})  # nova tentativa recomeça a contagem
        os.makedirs(pasta_dia, exist_ok=True)
        temp_dir = os.path.join(pasta_dia, f"TEMP_{login}_{threading.current_thread().name}_{tentativa}")
        shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)

        try:
            with Navegador(temp_dir) as driver:
                driver.set_page_load_timeout(45)
                wait = WebDriverWait(driver, 30)
                driver.set_window_size(1100, 900)
                driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                                       {"source": JS_ANULA_PRINT + JS_ESCUTA_API})
                carregar_pagina(driver, URL_PORTAL, max_tentativas=3)

                logging.info(f"Tentando login para CPF: {login} (Tentativa {tentativa}/{max_tentativas_login})...")
                ok = fazer_login(driver, wait, login, senha)
                portal_respondeu()  # aceitou ou recusou a senha: em todo caso, não está bloqueando
                if not ok:
                    logging.error(f"Credenciais inválidas para CPF: {login}")
                    registrar_falha(cred)
                    marcar(status="erro_senha", motivo="O portal recusou a senha. Confira com o cliente, corrija na "
                                                       "lista (Adicionar servidores) e tente de novo.")
                    return None

                abrir_tela_holerites(driver, wait, login)
                checar_parada()

                nome = obter_nome_cliente(wait, login)
                base_cli = pasta_do_cliente(pasta_dia, nome)
                path_cli = os.path.join(base_cli, nome)
                marcar(nome=nome, pasta=path_cli, status="holerites")
                if base_cli != pasta_dia:
                    logging.info(f"{nome}: continuando na pasta onde ficou incompleto: {path_cli}")
                try:
                    os.makedirs(path_cli, exist_ok=True)
                    with open(os.path.join(path_cli, f"{nome}.txt"), "w") as f:
                        f.write(f"Login: {login}\nSenha: {senha}\n")
                except OSError:
                    pass

                estado = carregar_checklist(path_cli)  # progresso de uma execução anterior que parou no meio
                logging.info(f"Iniciando varredura de holerites: {nome}")
                vinculos, erros = baixar_holerites(driver, wait, temp_dir, base_cli, nome, estado)
                checar_parada()
                logging.info(f"Finalizado holerites de: {nome}. Iniciando retratos funcionais...")
                erros += baixar_retratos(driver, wait, base_cli, nome, vinculos, estado)
                logging.info(f"Finalizado processamento de: {nome}")
                return path_cli, erros

        except Exception as e:
            if shutdown_event.is_set():
                return None  # erro provocado pela própria parada: não conta como falha do cliente
            if isinstance(e, ERROS_TRANSITORIOS) and tentativa < max_tentativas_login:
                logging.warning(f"Instabilidade de conexão/rede no processamento de {login} "
                                f"(Tentativa {tentativa}/{max_tentativas_login}): {resumo_erro(e)[:120]}. "
                                "Reiniciando navegador...")
                pausar_portal(resumo_erro(e)[:120])
                continue
            logging.error(f"Erro crítico no processamento de {login}: {resumo_erro(e)}")
            registrar_falha(cred)
            marcar(status="erro", motivo=f"O robô parou neste servidor: {resumo_erro(e)[:200]}. Tente de novo: "
                                         "ele baixa só o que falta.")
            return None
        finally:
            # Roda depois do `with`: o Chrome já fechou e soltou os arquivos da pasta temporária
            shutil.rmtree(temp_dir, ignore_errors=True)


# Fila do lote em andamento: os navegadores tiram dela; adicionar_ao_lote põe no fim (cliente novo ou "Tentar de novo")
_fila: list[dict] = []
_fila_lock = threading.Lock()
_navegadores_ativos = 0
_contagem = {"total": 0, "finalizados": 0}


def adicionar_ao_lote(cred: dict) -> bool:
    """Põe o cliente no lote que está rodando. False = não há lote rodando (ele espera o próximo Iniciar)."""
    with _fila_lock:
        # Só entra se ainda há navegador no laço: ele confere a fila de novo antes de sair
        if _navegadores_ativos <= 0 or shutdown_event.is_set():
            return False
        novo_cliente(cred["login"])
        for c in _fila:  # já estava esperando a vez: só atualiza (senha corrigida, por exemplo)
            if c["login"] == cred["login"]:
                c.update(cred)
                return True
        _fila.append(cred)
        _contagem["total"] += 1
        return True


def _marcar_interrompido() -> None:
    with _clientes_lock:
        c = clientes.get(getattr(contexto, "login", None))
        if c is not None and c["status"] in EM_ANDAMENTO:
            c["status"] = "interrompido"


def processar_cliente(cred: dict, pasta_dia: str, enviar_drive: bool = True) -> bool:
    """Processa o cliente e, se holerites e retratos saíram sem erro, envia a pasta ao Drive (quando ativado).
    Devolve False se a parada o interrompeu no meio: esse cliente não conta como finalizado no progresso."""
    contexto.login = cred["login"]
    try:
        res = processar_login_worker(cred, pasta_dia)
    except Interrompido:
        _marcar_interrompido()
        return False
    if shutdown_event.is_set():
        if cred in logins_falhos:
            return True  # senha errada antes da parada: esse terminou
        _marcar_interrompido()  # o resto ficou pela metade
        return False
    if not res:
        return True  # login inválido ou erro crítico: terminou (como falha)
    path_cli, erros = res
    nome = os.path.basename(path_cli)
    if erros:
        logging.warning(f"{nome}: {erros} erro(s) — pasta mantida no computador, não enviada ao Drive.")
        clientes_com_erro.append(nome)
        marcar(status="erro_parcial", motivo=f"{erros} item(ns) não baixaram. A pasta ficou no computador e não foi "
                                             "ao Drive. Tente de novo: o robô baixa só o que falta.")
    elif enviar_drive:
        marcar(status="drive")
        local = enviar_para_drive(path_cli)
        if local:
            marcar(status="concluido", pasta=local)
        else:
            marcar(status="erro_parcial", motivo="Não foi possível enviar ao Drive. A pasta ficou no computador; "
                                                 "o motivo está no registro.")
    else:
        logging.info(f"{nome}: concluído. Envio ao Drive desativado — pasta mantida em {path_cli}.")
        marcar(status="concluido")
    return True


def executar_lote(creds: list[dict], base_dir: str, max_workers: int, enviar_drive: bool,
                  ao_progredir: Callable[[int, int], None], por_vez: int = 1) -> None:
    """Roda todos os clientes em paralelo (um Chrome por thread), pedindo `por_vez` holerites à API de cada vez.
    ao_progredir(finalizados, total) a cada cliente que terminou; os interrompidos pela parada não contam."""
    global holerites_por_vez
    holerites_por_vez = max(0, int(por_vez))
    logging.info(f"Disparando automação com {max_workers} navegadores simultâneos, "
                 f"{holerites_por_vez or 'todos os'} holerite(s) de cada vez pela API...")
    pasta_dia = os.path.join(base_dir, datetime.now().strftime("%d-%m-%Y"))  # pasta do dia em que a execução começou
    logging.info(f"Diretório de salvamento: {pasta_dia}")
    logging.info("Envio ao Drive: ATIVADO" if enviar_drive else "Envio ao Drive: DESATIVADO (pastas ficam na pasta de destino)")

    global _navegadores_ativos
    for c in creds:
        novo_cliente(c["login"])
    with _fila_lock:
        _fila[:] = list(creds)
        _navegadores_ativos = max_workers
        _contagem.update(total=len(creds), finalizados=0)

    def navegador():
        """Cada tarefa do pool = um Chrome: pega o próximo cliente da fila até ela acabar (ou o usuário parar)."""
        global _navegadores_ativos
        saiu = False
        try:
            while True:
                with _fila_lock:
                    if not _fila or shutdown_event.is_set():
                        _navegadores_ativos -= 1  # no mesmo trecho travado: adicionar_ao_lote não perde ninguém
                        saiu = True
                        return
                    cred = _fila.pop(0)
                try:
                    terminou = processar_cliente(cred, pasta_dia, enviar_drive)
                except Exception as e:  # erro fora dos tratamentos do worker (ex.: sem permissão na pasta)
                    logging.error(f"Erro inesperado no processamento de {cred['login']}: {resumo_erro(e)}")
                    registrar_falha(cred)
                    marcar(cred["login"], status="erro", motivo=f"Erro inesperado: {resumo_erro(e)[:200]}")
                    terminou = True
                if terminou:
                    with _fila_lock:
                        _contagem["finalizados"] += 1
                        feitos, total = _contagem["finalizados"], _contagem["total"]
                    ao_progredir(feitos, total)
        finally:
            if not saiu:
                with _fila_lock:
                    _navegadores_ativos -= 1

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="navegador") as executor:
        for _ in range(max_workers):
            executor.submit(navegador)
    finalizados, total = _contagem["finalizados"], _contagem["total"]

    if shutdown_event.is_set():
        logging.warning(f"EXECUÇÃO INTERROMPIDA: {finalizados} de {total} servidores finalizados. "
                        "Rode de novo a mesma lista: o robô continua de onde parou.")
    else:
        logging.info("TODAS AS TAREFAS FORAM PROCESSADAS.")
    if logins_falhos:
        logging.warning(f"Total de logins com falha: {len(logins_falhos)}")
    if clientes_com_erro:
        logging.warning(f"Ficaram no computador por erro (não foram ao Drive): {', '.join(clientes_com_erro)}. "
                        "Rode de novo: o robô só baixa o que falta.")
