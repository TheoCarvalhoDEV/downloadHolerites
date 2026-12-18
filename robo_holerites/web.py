"""Interface web do Robô de Holerites: a mesma automação, controlada pelo navegador.
Rode: python web.py  -> abre http://127.0.0.1:8765

ponytail: atende só este computador (127.0.0.1). As senhas dos clientes passam por aqui e ficam só na memória
deste programa (a página nunca as recebe de volta); abrir para a rede do escritório exige login e HTTPS antes.
"""

import json
import logging
import os
import socket
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

import automation
from core import (abortar_desligamento, agendar_desligamento, analisar_credenciais, esperar_drive_sincronizar,
                  ler_credenciais, resumo_erro)

ENDERECO = ("127.0.0.1", 8765)
PAGINA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web.html")
PASTA_PADRAO = os.path.join(os.path.expanduser("~"), "Desktop", "Holerites")
COM_ERRO = ("erro_senha", "erro_parcial", "erro", "interrompido")  # situações em que "Tentar de novo" vale
CONFIG = os.path.join(os.getenv("APPDATA") or os.path.expanduser("~"), "robo_holerites.json")  # configurações lembradas

log: list[tuple[str, str, Optional[str]]] = []  # (nível, linha, login do cliente). ponytail: cresce sem limite
execucao: Optional[threading.Thread] = None
senhas: dict[str, str] = {}  # login -> senha, só na memória deste programa
ids: dict[str, str] = {}  # id usado na página ("s1") -> login: a página não recebe o CPF inteiro
config = {"pasta": PASTA_PADRAO, "navegadores": 3, "por_vez": 5, "drive": True, "desligar": False}
inicio = ""  # hora em que o lote começou
pendentes: dict[str, threading.Event] = {}  # login -> esperando o clique manual em [Holerite]
desligamento = {"situacao": "", "cancelado": threading.Event()}  # situacao: "", "aguardando_drive" ou "agendado"


class LogNaMemoria(logging.Handler):
    def emit(self, record):
        # O log é gravado na thread do navegador que o escreveu: contexto.login diz de qual cliente é a linha
        log.append((record.levelname, self.format(record), getattr(automation.contexto, "login", None)))


def aguardar_clique_na_pagina(login: str) -> None:
    """No lugar da janela do Tkinter: a página mostra o aviso com o botão 'Já cliquei'."""
    feito = pendentes[login] = threading.Event()
    try:
        while not feito.wait(1):
            automation.checar_parada()
    finally:
        pendentes.pop(login, None)


def rodando() -> bool:
    return execucao is not None and execucao.is_alive()


def situacao() -> str:
    if desligamento["situacao"]:
        return "desligando"
    if execucao is None:
        return "aguardando"
    if execucao.is_alive():
        return "interrompendo" if automation.shutdown_event.is_set() else "executando"
    return "interrompido" if automation.shutdown_event.is_set() else "concluido"


def mascarar(cpf: str) -> str:
    d = "".join(c for c in cpf if c.isdigit())
    return f"•••.{d[3:6]}.{d[6:9]}-••" if len(d) == 11 else cpf[:3] + "•••"


def entrar_na_fila(login: str) -> None:
    """Entra no lote que está rodando, se houver; senão espera o próximo Iniciar."""
    if not (rodando() and automation.adicionar_ao_lote({"login": login, "password": senhas[login]})):
        automation.novo_cliente(login)


def adicionar(dados: dict) -> Optional[str]:
    creds = ler_credenciais(str(dados.get("credenciais", "")))
    if not creds:
        return "Não achei nenhum login com senha no texto. Confira a lista ou cole de outro jeito."
    for c in creds:
        login = c["login"]
        if login not in senhas:
            ids[f"s{len(ids) + 1}"] = login
        senhas[login] = c["password"]  # mesmo login de novo = senha corrigida
        if automation.clientes.get(login, {}).get("status") not in automation.EM_ANDAMENTO:
            entrar_na_fila(login)
        if c.get("nome") and not automation.clientes.get(login, {}).get("nome"):
            automation.marcar(login, nome=c["nome"])  # nome da lista, até o portal mostrar o oficial
    logging.info(f"{len(creds)} servidor(es) adicionado(s) à fila.")
    return None


def previa(dados: dict) -> dict:
    """O que o robô entendeu do texto colado, para a pessoa conferir antes de adicionar (sem as senhas)."""
    creds, nao_entendidas = analisar_credenciais(str(dados.get("credenciais", "")))
    return {"itens": [{"cpf": mascarar(c["login"]), "nome": c.get("nome", ""), "novo": c["login"] not in senhas}
                      for c in creds],
            "nao_entendidas": [linha[:140] for linha in nao_entendidas[:100]]}


def ler_planilha(dados: dict) -> dict:
    """Planilha .xlsx arrastada na página -> texto com as colunas separadas por tab (a leitura faz o resto)."""
    import base64
    import io
    from openpyxl import load_workbook
    nome = str(dados.get("nome", "")).lower()
    if not nome.endswith((".xlsx", ".xlsm")):
        return {"erro": "Planilha .xls antiga: abra no Excel e salve como .xlsx ou CSV."}
    try:
        livro = load_workbook(io.BytesIO(base64.b64decode(dados.get("base64", ""))), read_only=True, data_only=True)
    except Exception as e:
        return {"erro": f"Não consegui abrir a planilha: {resumo_erro(e)}"}
    linhas = []
    for aba in livro.worksheets:
        for valores in aba.iter_rows(values_only=True):
            celulas = [str(int(v)) if isinstance(v, float) and v.is_integer() else str(v).strip()
                       for v in valores if v is not None and str(v).strip()]
            if celulas:
                linhas.append("\t".join(celulas))
    return {"erro": None, "texto": "\n".join(linhas)}


def aplicar_config(dados: dict) -> None:
    """Valida as configurações e grava em CONFIG, para o robô abrir com elas da próxima vez.
    "Desligar o PC" não é gravado: esquecido ligado, desligaria o computador num lote futuro."""
    config.update(pasta=str(dados.get("pasta") or "").strip() or PASTA_PADRAO,
                  navegadores=min(max(int(dados.get("navegadores", 3)), 1), 8),
                  por_vez=min(max(int(dados.get("por_vez", 5)), 0), 10),  # holerites pedidos à API juntos; 0 = todos
                  drive=bool(dados.get("drive", True)), desligar=bool(dados.get("desligar", False)))
    try:
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in config.items() if k != "desligar"}, f, ensure_ascii=False, indent=1)
    except OSError:
        pass  # sem gravar, o robô só volta ao padrão na próxima abertura


def carregar_config() -> None:
    try:
        with open(CONFIG, encoding="utf-8") as f:
            aplicar_config(json.load(f))
    except (OSError, ValueError, TypeError, AttributeError):
        pass  # 1ª vez ou arquivo estragado: fica o padrão


def iniciar(dados: dict) -> Optional[str]:
    """Dispara um lote com quem está na fila (ou foi interrompido). Devolve a mensagem de erro, ou None."""
    global execucao, inicio
    if rodando():
        return "Já existe um lote em andamento."
    if desligamento["situacao"]:
        return "Cancele o desligamento antes de iniciar outro lote."
    aplicar_config(dados)
    creds =[{"login": login, "password": senhas[login]} for login in ids.values()
             if automation.clientes.get(login, {}).get("status") in ("fila", "interrompido")]
    if not creds:
        return "Nenhum servidor na fila. Use Adicionar servidores (ou Tentar de novo em quem teve erro)."
    automation.preparar_execucao()
    inicio = datetime.now().strftime("%H:%M")
    execucao = threading.Thread(target=rodar, args=(creds, dict(config)), daemon=True)
    execucao.start()
    return None


def rodar(creds: list[dict], cfg: dict) -> None:
    try:
        automation.executar_lote(creds, cfg["pasta"], cfg["navegadores"], cfg["drive"],
                                 ao_progredir=lambda feitos, total: None, por_vez=cfg["por_vez"])
    except Exception as e:
        logging.error(f"Execução abortada: {resumo_erro(e)}")
        return
    if cfg["desligar"] and not automation.shutdown_event.is_set():
        desligar_quando_sincronizar(cfg["drive"])


def desligar_quando_sincronizar(drive: bool) -> None:
    """Espera o Drive terminar de enviar e agenda o desligamento em 60 s (Cancelar desligamento desfaz)."""
    cancelado = threading.Event()
    desligamento.update(situacao="aguardando_drive", cancelado=cancelado)
    if drive:  # sem envio ao Drive não há o que esperar
        logging.info("Aguardando o Google Drive terminar de enviar os arquivos para desligar o PC...")
        try:
            esperar_drive_sincronizar(cancelado)
        except Exception as e:
            logging.error(f"Não foi possível acompanhar o envio do Drive ({e}). O PC NÃO será desligado.")
            desligamento["situacao"] = ""
            return
    if cancelado.is_set():
        return
    agendar_desligamento(60)
    if cancelado.is_set():  # cancelou no meio do agendamento
        abortar_desligamento()
        return
    desligamento["situacao"] = "agendado"
    logging.warning("Drive sincronizado. O PC vai desligar em 60 segundos — clique em Cancelar desligamento para impedir.")


def cancelar_desligamento() -> None:
    desligamento["cancelado"].set()
    abortar_desligamento()  # desfaz se já agendou
    desligamento["situacao"] = ""
    logging.info("Desligamento cancelado.")


def repetir(login: str) -> Optional[str]:
    if automation.clientes.get(login, {}).get("status") not in COM_ERRO:
        return "Este servidor não precisa ser repetido."
    automation.contexto.login = login  # a linha abaixo vai para o registro deste servidor
    logging.info("de volta à fila: o robô vai baixar só o que falta.")
    entrar_na_fila(login)
    return None


def abrir_pasta(login: str) -> Optional[str]:
    pasta = automation.clientes.get(login, {}).get("pasta") or ""
    if not os.path.isdir(pasta):
        return "A pasta deste servidor ainda não existe: ela é criada depois do login."
    os.startfile(pasta)  # só caminhos que o próprio robô criou, nunca um caminho vindo da página
    return None


def estado(desde: int) -> dict:
    desde = max(desde, len(log) - 2000)  # página aberta no meio de um lote longo: só o final do log
    id_de = {login: i for i, login in ids.items()}
    with automation._clientes_lock:
        servidores = [{**automation.ZERADO, "nome": "", "pasta": "", **automation.clientes.get(login, {}),
                       "id": i, "cpf": mascarar(login)} for i, login in ids.items()]
    return {
        "situacao": situacao(),
        "motivo": automation.motivo_parada,
        "inicio": inicio,
        "config": config,
        "desligamento": desligamento["situacao"],
        "servidores": servidores,
        "pendentes": [id_de[login] for login in list(pendentes) if login in id_de],
        "log": [(nivel, linha, id_de.get(login)) for nivel, linha, login in log[desde:]],
        "log_fim": len(log),
    }


class Rotas(BaseHTTPRequestHandler):
    def do_GET(self):
        if not self._host_local():
            return
        url = urlparse(self.path)
        if url.path == "/":
            with open(PAGINA, "rb") as f:
                self._responder(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/api/estado":
            self._json(estado(int(parse_qs(url.query).get("log", ["0"])[0])))
        else:
            self._responder(404, b"", "text/plain")

    def do_POST(self):
        # Só JSON e só deste endereço: impede que outro site aberto no navegador dispare ou pare o robô
        if not self._host_local():
            return
        if self.headers.get("Content-Type") != "application/json":
            return self._responder(415, b"", "text/plain")
        try:
            dados = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            login = ids.get(str(dados.get("id", "")))
            erro = None
            if self.path == "/api/previa":
                return self._json(previa(dados))
            elif self.path == "/api/planilha":
                resposta = ler_planilha(dados)
                return self._json(resposta, 400 if resposta["erro"] else 200)
            elif self.path == "/api/adicionar":
                erro = adicionar(dados)
            elif self.path == "/api/iniciar":
                erro = iniciar(dados)
            elif self.path == "/api/config":
                if not rodando():  # com lote rodando, as mudanças são gravadas no próximo Iniciar
                    aplicar_config(dados)
            elif self.path == "/api/parar":
                if rodando() and not automation.shutdown_event.is_set():
                    logging.warning("Interrupção solicitada! Aguardando encerramento dos navegadores...")
                    automation.shutdown_event.set()
            elif self.path == "/api/cancelar-desligamento":
                cancelar_desligamento()
            elif self.path in ("/api/manual", "/api/repetir", "/api/abrir"):
                if login is None:
                    erro = "Servidor não encontrado."
                elif self.path == "/api/manual":
                    if feito := pendentes.get(login):
                        feito.set()
                elif self.path == "/api/repetir":
                    erro = repetir(login)
                else:
                    erro = abrir_pasta(login)
            else:
                return self._responder(404, b"", "text/plain")
        except (ValueError, TypeError, AttributeError) as e:
            erro = f"Pedido inválido: {e}"
        self._json({"erro": erro}, 400 if erro else 200)

    def _host_local(self) -> bool:
        if self.headers.get("Host") in (f"127.0.0.1:{ENDERECO[1]}", f"localhost:{ENDERECO[1]}"):
            return True
        self._responder(403, b"", "text/plain")
        return False

    def _json(self, obj, codigo: int = 200):
        self._responder(codigo, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _responder(self, codigo: int, corpo: bytes, tipo: str):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def log_message(self, *args):
        pass  # sem uma linha no terminal a cada consulta da página


def main():
    url = f"http://{ENDERECO[0]}:{ENDERECO[1]}"
    with socket.socket() as s:
        if s.connect_ex(ENDERECO) == 0:  # já está aberto (clicou no atalho de novo): só mostra a página
            webbrowser.open(url)
            return
    carregar_config()
    automation.pedir_clique_manual = aguardar_clique_na_pagina
    handler = LogNaMemoria()
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%H:%M:%S"))
    raiz = logging.getLogger()
    raiz.setLevel(logging.INFO)
    raiz.addHandler(handler)

    servidor = ThreadingHTTPServer(ENDERECO, Rotas)
    logging.info("Sistema inicializado. Pronto para iniciar operações.")
    print(f"Interface web em {url}  (Ctrl+C para encerrar)")
    webbrowser.open(url)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("Encerrando: aguardando os navegadores fecharem...")
        automation.shutdown_event.set()


if __name__ == "__main__":
    main()
