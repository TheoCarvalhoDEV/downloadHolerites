"""Interface web (versão de teste) do Robô de Holerites: a mesma automação, controlada pelo navegador.
Rode: python web.py  -> abre http://127.0.0.1:8765

ponytail: atende só este computador (127.0.0.1). As senhas dos clientes passam por aqui;
abrir para a rede do escritório exige login e HTTPS antes.
"""

import json
import logging
import os
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

import automation
from core import ler_credenciais, resumo_erro

ENDERECO = ("127.0.0.1", 8765)
PAGINA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web.html")
PASTA_PADRAO = os.path.join(os.path.expanduser("~"), "Desktop", "Holerites")

log: list[tuple[str, str]] = []  # (nível, linha). ponytail: cresce sem limite; um lote enorme ocupa alguns MB
execucao: Optional[threading.Thread] = None
progresso = {"total": 0, "concluidos": 0}
pendentes: dict[str, threading.Event] = {}  # login -> esperando o clique manual em [Holerite]


class LogNaMemoria(logging.Handler):
    def emit(self, record):
        log.append((record.levelname, self.format(record)))


def aguardar_clique_na_pagina(login: str) -> None:
    """No lugar da janela do Tkinter: a página mostra o aviso com o botão 'Já cliquei'."""
    feito = pendentes[login] = threading.Event()
    try:
        while not feito.wait(1):
            automation.checar_parada()
    finally:
        pendentes.pop(login, None)


def situacao() -> str:
    if execucao is None:
        return "aguardando"
    if execucao.is_alive():
        return "interrompendo" if automation.shutdown_event.is_set() else "executando"
    return "interrompido" if automation.shutdown_event.is_set() else "concluido"


def iniciar(dados: dict) -> Optional[str]:
    """Dispara um lote. Devolve a mensagem de erro, ou None se começou."""
    global execucao
    if execucao is not None and execucao.is_alive():
        return "Já existe uma execução em andamento."
    creds = ler_credenciais(str(dados.get("credenciais", "")))
    if not creds:
        return "Nenhuma credencial válida. Use uma por linha: CPF;SENHA"
    pasta = str(dados.get("pasta") or "").strip() or PASTA_PADRAO
    navegadores = min(max(int(dados.get("navegadores", 3)), 1), 8)
    por_vez = min(max(int(dados.get("por_vez", 5)), 1), 10)  # holerites pedidos à API ao mesmo tempo
    drive = bool(dados.get("drive", True))

    automation.preparar_execucao()
    progresso.update(total=len(creds), concluidos=0)
    execucao = threading.Thread(target=rodar, args=(creds, pasta, navegadores, drive, por_vez), daemon=True)
    execucao.start()
    return None


def rodar(creds: list[dict], pasta: str, navegadores: int, drive: bool, por_vez: int) -> None:
    try:
        automation.executar_lote(creds, pasta, navegadores, drive,
                                 ao_progredir=lambda feitos, total: progresso.update(concluidos=feitos),
                                 por_vez=por_vez)
    except Exception as e:
        logging.error(f"Execução abortada: {resumo_erro(e)}")


def estado(desde: int) -> dict:
    desde = max(desde, len(log) - 2000)  # página aberta no meio de um lote longo: só o final do log
    return {
        "situacao": situacao(),
        "motivo": automation.motivo_parada,
        "total": progresso["total"],
        "concluidos": progresso["concluidos"],
        "falhas": len(automation.logins_falhos),
        "com_erro": list(automation.clientes_com_erro),
        "pendentes": list(pendentes),
        "log": log[desde:],
        "log_fim": len(log),
        "pasta_padrao": PASTA_PADRAO,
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
            if self.path == "/api/iniciar":
                erro = iniciar(dados)
            elif self.path == "/api/parar":
                logging.warning("Interrupção solicitada! Aguardando encerramento dos navegadores...")
                automation.shutdown_event.set()
                erro = None
            elif self.path == "/api/manual":
                if feito := pendentes.get(dados.get("login")):
                    feito.set()
                erro = None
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
    automation.pedir_clique_manual = aguardar_clique_na_pagina
    handler = LogNaMemoria()
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%H:%M:%S"))
    raiz = logging.getLogger()
    raiz.setLevel(logging.INFO)
    raiz.addHandler(handler)

    servidor = ThreadingHTTPServer(ENDERECO, Rotas)
    url = f"http://{ENDERECO[0]}:{ENDERECO[1]}"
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
