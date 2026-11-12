"""Regras de negócio sem Selenium nem interface: nomes dos PDFs, pastas, checklist,
envio ao Drive e desligamento do PC."""

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Optional
from unicodedata import normalize

DRIVE_DIR = r"G:\Drives compartilhados\PRODUÇÃO JURÍDICA\THEO\HOLERITES [2026]"
PASTA_RETRATOS = "Retratos Funcionais"
# Retomada: vínculo que o checklist dá como completo há menos que isso é pulado sem abrir no portal.
# Passado esse prazo ele é verificado de novo, para pegar holerites publicados nesse meio-tempo.
VALIDADE_CHECKLIST = timedelta(days=7)


def resumo_erro(e: BaseException) -> str:
    """1ª linha útil da exceção (as do Selenium trazem um stacktrace enorme do chromedriver)."""
    texto = (getattr(e, "msg", None) or str(e)).strip()
    return texto.splitlines()[0] if texto else type(e).__name__


def sanitizar_nome_pasta(nome: str) -> str:
    """Tira acentos e caracteres proibidos no Windows: 'JOSÉ  DA/SILVA' -> 'JOSE DASILVA'."""
    sem_acento = normalize("NFKD", nome).encode("ASCII", "ignore").decode("ASCII")
    return " ".join(re.sub(r'[<>:"/\\|?*]', "", sem_acento).split())


def ler_credenciais(texto: str) -> list[dict]:
    """Uma credencial por linha: CPF;SENHA, CPF,SENHA ou CPF<TAB>SENHA. Ignora linhas vazias e com #."""
    creds = []
    for linha in texto.splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#"):
            continue
        partes = [p.strip() for p in re.split(r"[;,\t]", linha)]
        if len(partes) >= 2 and partes[0] and partes[1]:
            creds.append({"login": partes[0], "password": partes[1]})
    return creds


# ==============================================================================
# DATAS E NOMES DOS HOLERITES
# ==============================================================================

def extrair_data_desc(texto: str) -> tuple[Optional[datetime], Optional[str]]:
    """Item do dropdown de competências do portal -> (data, descrição).

    '03/2024 - Folha Normal'  -> (datetime(2024, 3, 1), 'Folha Normal')
    '03/2024'                 -> (datetime(2024, 3, 1), 'Normal')
    qualquer outro formato    -> (None, None): o item é ignorado
    """
    data_txt, sep, desc = texto.partition(" - ")
    try:
        data = datetime.strptime(data_txt.strip(), "%m/%Y")
    except ValueError:
        return None, None
    return data, desc.strip() if sep else "Normal"


def nomear_holerites(vinculo: str, holerites: list[dict]) -> None:
    """Ordena os holerites de UM vínculo e grava h['nome_final'] em cada um (in place).

    Padrão "MM VV AAAA.pdf" (mês, vínculo com 2 dígitos, ano), ex.: "03 01 2024.pdf".
    - Mês com mais de um holerite: todos ganham sufixo na ordem -> "03 01 2024 [01].pdf", "[02]"...
    - Rescisão: "03 01 2024 [Rescisao].pdf"; a 2ª rescisão do mês vira "03 01 2024 [Rescisao] [02].pdf".
    - A contagem do mês INCLUI as rescisões: 1 normal + 1 rescisão => o normal sai "03 01 2024 [01].pdf".

    ATENÇÃO: a retomada ("já salvo" no PC ou no Drive) compara por esses nomes. Mudar a ordenação
    ou o padrão faz o robô baixar tudo de novo com outros nomes e duplicar arquivos no Drive.
    """
    # Ordem estável (data, texto do portal): os sufixos [01], [02] saem iguais em toda execução
    holerites.sort(key=lambda h: (h["data"], h["texto_original"]))
    por_mes = Counter(f"{h['data']:%m%Y}" for h in holerites)
    usados = Counter()  # quantas vezes cada nome-base já saiu neste vínculo
    for h in holerites:
        base = f"{h['data']:%m} {vinculo} {h['data']:%Y}"
        desc = h["descricao"].lower()
        if "rescisão" in desc or "rescisao" in desc:
            chave = f"{base} [Rescisao]"
            usados[chave] += 1
            n = usados[chave]
            h["nome_final"] = f"{chave}.pdf" if n == 1 else f"{chave} [{n:02d}].pdf"
        elif por_mes[f"{h['data']:%m%Y}"] > 1:
            usados[base] += 1
            h["nome_final"] = f"{base} [{usados[base]:02d}].pdf"
        else:
            h["nome_final"] = f"{base}.pdf"


def texto_lista(texto: str) -> str:
    """Texto de um item da lista de meses com os espaços normalizados (para casar tela e API)."""
    return " ".join(str(texto).split())


def itens_mesano(resposta) -> dict:
    """Lista de meses que a API do portal devolve em /holerites/mesano, por texto do item:
    {"10/2026 - Folha Normal Outubro/2026": {"mesAno": "01/10/2026", "numFolha": 1}, ...}.
    O "combo" da API é o mesmo texto da lista da tela: é por ele que cada holerite da tela acha o seu."""
    itens = {}
    for i in resposta if isinstance(resposta, list) else []:
        try:
            itens[texto_lista(i["combo"])] = {"mesAno": str(i["mesAno"]), "numFolha": int(i["numeroFolha"])}
        except (KeyError, TypeError, ValueError):
            continue
    return itens


# ==============================================================================
# PASTAS, RETOMADA E CHECKLIST
# ==============================================================================

def pasta_do_cliente(pasta_dia: str, nome: str) -> str:
    """Onde salvar o cliente: na pasta do dia, ou na pasta (de outro dia, ou a antiga sem data) em que ele
    ficou incompleto — assim retoma de onde parou, sem baixar de novo nem dividir o cliente em duas pastas.

    Ordem de busca: pasta do dia -> raiz (layout antigo, sem data) -> demais pastas de dia.
    CONCLUIDOS fica de fora: cliente que já foi ao Drive começa do zero (e o ja_salvo acha os PDFs no Drive).
    """
    raiz = os.path.dirname(pasta_dia)
    outras = [os.path.join(raiz, d) for d in sorted(os.listdir(raiz)) if d != "CONCLUIDOS"]
    for base in [pasta_dia, raiz] + outras:
        if os.path.isdir(os.path.join(base, nome)):
            return base
    return pasta_dia


def ja_salvo(base_dir: str, *partes: str) -> bool:
    """Arquivo já está no computador ou no Drive: permite retomar de onde parou após queda/desligamento."""
    return any(os.path.exists(os.path.join(raiz, *partes)) for raiz in (base_dir, DRIVE_DIR))


def carregar_checklist(path_cli: str) -> dict:
    """Progresso salvo do cliente (_checklist.json), para retomar de onde parou:
    {"holerites": {vínculo: {"lido_em": iso|None, "itens": [...]}}, "retratos": {vínculo: salvo?}}.
    Sem arquivo ou ilegível: estado vazio, e o robô verifica tudo como na 1ª vez."""
    try:
        with open(os.path.join(path_cli, "_checklist.json"), encoding="utf-8") as f:
            estado = json.load(f)
    except (OSError, ValueError):
        estado = {}
    estado.setdefault("holerites", {})
    estado.setdefault("retratos", {})
    return estado


def vinculo_completo(base_dir: str, nome: str, vinculo: str, info: dict) -> bool:
    """O vínculo pode ser pulado na retomada? Só se a lista dele foi lida há menos de VALIDADE_CHECKLIST
    e TODOS os PDFs da lista estão no PC ou no Drive (confere os arquivos, não só as marcas do checklist)."""
    lido_em = info.get("lido_em")
    if not lido_em or datetime.now() - datetime.fromisoformat(lido_em) > VALIDADE_CHECKLIST:
        return False
    return all(ja_salvo(base_dir, nome, f"Vínculo {vinculo}", h["nome_final"]) for h in info["itens"])


def salvar_checklist(path_cli: str, estado: dict) -> None:
    """Grava o progresso do cliente: _checklist.json (lido pelo robô na retomada) e _CHECKLIST.txt (para conferir)."""
    linhas = []
    for vinc, info in sorted(estado["holerites"].items()):
        itens = info["itens"]
        if info["lido_em"]:
            lido = datetime.fromisoformat(info["lido_em"]).strftime("%d/%m/%Y %H:%M")
            linhas.append(f"Vínculo {vinc}  ({sum(h['ok'] for h in itens)}/{len(itens)})  lista lida em {lido}")
        else:
            linhas.append(f"Vínculo {vinc}  (lista de holerites não abriu: será verificado de novo)")
        linhas += [f"  [{'x' if h['ok'] else ' '}] {h['texto_original']}  ->  {h['nome_final']}" for h in itens]
        linhas.append("")
    retratos = estado["retratos"]
    if retratos:
        linhas.append(f"{PASTA_RETRATOS}  ({sum(retratos.values())}/{len(retratos)})")
        linhas += [f"  [{'x' if ok else ' '}] Vínculo {v}  ->  {v}.pdf" for v, ok in sorted(retratos.items())]
    # ponytail: sem gravação atômica; se o PC desligar no meio e o .json corromper, a retomada verifica tudo
    try:
        with open(os.path.join(path_cli, "_checklist.json"), "w", encoding="utf-8") as f:
            json.dump(estado, f, ensure_ascii=False, indent=1, default=str)  # default=str: datas dos itens
        with open(os.path.join(path_cli, "_CHECKLIST.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(linhas))
    except OSError:
        pass


# ==============================================================================
# GOOGLE DRIVE E DESLIGAMENTO
# ==============================================================================

def enviar_para_drive(path_local: str) -> None:
    """Copia a pasta do cliente para o Drive e, se der certo, guarda a cópia local em <pasta destino>\\CONCLUIDOS."""
    nome = os.path.basename(path_local)
    destino = os.path.join(DRIVE_DIR, nome)
    try:
        shutil.copytree(path_local, destino, dirs_exist_ok=True)
        logging.info(f"Enviado para o Drive: {destino}")
    except OSError as e:
        logging.error(f"Erro ao enviar para o Drive ({path_local}): {e}. Arquivos mantidos no computador.")
        return

    concluidos = os.path.join(os.path.dirname(path_local), "CONCLUIDOS", nome)
    try:
        shutil.copytree(path_local, concluidos, dirs_exist_ok=True)  # junta com o que já estava lá (re-execução)
        shutil.rmtree(path_local)
        logging.info(f"Cópia guardada em: {concluidos}")
    except OSError as e:
        logging.error(f"Erro ao mover para CONCLUIDOS ({path_local}): {e}. Pasta mantida em {path_local}.")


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
        if cancelado.wait(intervalo):
            return
        atual = bytes_enviados()
        taxa = (atual - anterior) / intervalo
        anterior = atual
        if taxa > limiar:
            quieto_desde = time.time()
            logging.info(f"Drive ainda enviando ({taxa / 1024:.0f} KB/s)...")
        if time.time() - quieto_desde >= quieto_s:
            return
    logging.warning("Limite de espera do Drive atingido; seguindo para o desligamento.")


def agendar_desligamento(segundos: int = 60) -> None:
    subprocess.run(["shutdown", "/s", "/t", str(segundos), "/c",
                    "Robô de Holerites: tudo baixado e sincronizado com o Drive."],
                   creationflags=subprocess.CREATE_NO_WINDOW)


def abortar_desligamento() -> None:
    """Desfaz o desligamento agendado (sem efeito se não havia nenhum)."""
    subprocess.run(["shutdown", "/a"], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
