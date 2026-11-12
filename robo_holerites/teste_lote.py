"""TESTE: baixar vários holerites DE UMA VEZ pela API do portal (sem clicar um por um), com UM cliente.

Rode:  python teste_lote.py      (ou: python teste_lote.py 3   para pedir 3 de uma vez)

O portal é um app Angular que conversa com https://servicos.seplag.mt.gov.br/apiportalservidor/:
  POST /holerites/mesano  -> lista de meses (e folhas) do vínculo
  POST /holerites         -> dados de um holerite (traz o numeroFicha)
  POST /holerites/pdf     -> o PDF (em JSON, base64), pedido com o numeroFicha
O teste entra pela página (login com reCAPTCHA continua no navegador), baixa 1 holerite clicando, anota os
pedidos que a própria página fez e repete esses pedidos para N meses AO MESMO TEMPO, com o token da sessão.
Um dos N é o mesmo mês baixado clicando, para conferir se o PDF pela API sai igual.

Tudo fica em Desktop/Holerites/TESTE LOTE <data hora>/ (não mexe no checklist nem no Drive), com rede.txt
(pedidos e formato das respostas, sem senha/token e com CPF mascarado).
ponytail: N juntos = 2N pedidos de uma vez, o tipo de rajada que derruba o IP; rode uma vez, não em sequência.
"""

import base64
import getpass
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sys
import time
import unicodedata
from datetime import datetime

from pypdf import PdfReader
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

import automation as a
from core import extrair_data_desc, nomear_holerites

PASTA_TESTES = os.path.join(os.path.expanduser("~"), "Desktop", "Holerites")
MESES = ["JANEIRO", "FEVEREIRO", "MARCO", "ABRIL", "MAIO", "JUNHO", "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO",
         "NOVEMBRO", "DEZEMBRO"]
VISIVEIS = ("folha", "ficha", "mes", "ano", "vinculo", "pensionista")  # no rede.txt, só esses valores aparecem

# Roda antes do app: anota os pedidos de holerite que a página faz (e o token), sem mudar nada neles
JS_ESCUTA_API = r"""
(() => {
  window.__api = [];
  const abrir = XMLHttpRequest.prototype.open, enviar = XMLHttpRequest.prototype.send,
        cabecalho = XMLHttpRequest.prototype.setRequestHeader;
  XMLHttpRequest.prototype.open = function (metodo, url) {
    this.__p = {metodo, url: new URL(url, location.href).href};
    return abrir.apply(this, arguments);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
    if (k.toLowerCase() === 'authorization' && /^bearer /i.test(v)) window.__token = v;
    return cabecalho.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (corpo) {
    const p = this.__p;
    if (p && p.url.includes('/apiportalservidor/holerites')) {
      p.corpo = typeof corpo === 'string' ? corpo : '';
      this.addEventListener('loadend', () => {
        p.status = this.status;
        p.resposta = (this.responseType === '' || this.responseType === 'text') ? this.responseText
                                                                                   : '[' + this.responseType + ']';
        window.__api.push(p);
      });
    }
    return enviar.apply(this, arguments);
  };
})();
"""

# Os N holerites ao mesmo tempo: para cada mês, /holerites (numeroFicha) e depois /holerites/pdf
JS_LOTE = r"""
const [base, alvos, token, pronto] = [arguments[0], arguments[1], arguments[2], arguments[arguments.length - 1]];
const cab = {'Authorization': token, 'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*'};
const ler = async r => { const t = await r.text(); try { return JSON.parse(t); } catch (e) { return t; } };
const ficha = o => {
  if (o && typeof o === 'object') for (const [k, v] of Object.entries(o)) {
    if (['ficha', 'numeroficha'].includes(k.toLowerCase()) && typeof v === 'number') return v;
    const r = ficha(v); if (r !== undefined) return r;
  }
};
const pdf64 = o => typeof o === 'string' ? (o.startsWith('JVBER') ? o : undefined)
                 : (o && typeof o === 'object') ? Object.values(o).map(pdf64).find(x => x) : undefined;
const t0 = performance.now();
Promise.all(alvos.map(async alvo => {
  try {
    const corpo = {...base.corpo_hol, numFolha: alvo.numFolha, mesAno: alvo.mesAno};
    if ('mesAnoString' in base.corpo_hol) corpo.mesAnoString = alvo.mesAno;
    const r1 = await fetch(base.url_hol, {method: 'POST', headers: cab, body: JSON.stringify(corpo)});
    if (!r1.ok) return {erro: '/holerites respondeu ' + r1.status};
    const f = ficha(await ler(r1));
    if (f === undefined) return {erro: 'numeroFicha não veio'};
    const r2 = await fetch(base.url_pdf, {method: 'POST', headers: cab,
                                          body: JSON.stringify({...base.corpo_pdf, mesAno: alvo.mesAno, numeroFicha: f})});
    if (!r2.ok) return {erro: '/holerites/pdf respondeu ' + r2.status};
    const b64 = pdf64(await ler(r2));
    return b64 ? {b64, ficha: f} : {erro: 'o PDF não veio na resposta'};
  } catch (e) { return {erro: String(e)}; }
})).then(res => pronto({ms: performance.now() - t0, res}));
"""


def json_ou_texto(texto: str):
    try:
        return json.loads(texto)
    except (ValueError, TypeError):
        return texto


def achar_ficha(o):
    """O nº da ficha na resposta de /holerites (lá se chama "ficha"; no pedido do PDF, "numeroFicha")."""
    if isinstance(o, dict):
        for k, v in o.items():
            if k.lower() in ("ficha", "numeroficha") and isinstance(v, (int, float)):
                return int(v)
            if (r := achar_ficha(v)) is not None:
                return r
    if isinstance(o, list):
        for v in o:
            if (r := achar_ficha(v)) is not None:
                return r
    return None


def achar_pdf(o) -> bytes:
    """O PDF dentro da resposta: o 1º texto que começa com JVBER (= "%PDF" em base64)."""
    if isinstance(o, str):
        return base64.b64decode(o) if o.startswith("JVBER") else b""
    filhos = o.values() if isinstance(o, dict) else o if isinstance(o, list) else ()
    return next((p for p in map(achar_pdf, filhos) if p), b"")


def normalizar_mesano(v) -> str:
    """'01/10/2026', '2026-10-01T00:00:00' ou '10/2026' -> '01/10/2026'. '' se não for data."""
    v = str(v)
    if m := re.match(r"(\d{2})/(\d{2})/(\d{4})", v):
        return f"01/{m[2]}/{m[3]}"
    if m := re.match(r"(\d{4})-(\d{2})-\d{2}", v):
        return f"01/{m[2]}/{m[1]}"
    if m := re.fullmatch(r"(\d{2})/(\d{4})", v):
        return f"01/{m[1]}/{m[2]}"
    return ""


def meses_da_lista(o) -> list[dict]:
    """Itens de /holerites/mesano: [{mesAno, numFolha, texto}]. "combo" é o mesmo texto da lista da tela."""
    achados = []

    def andar(x):
        if isinstance(x, dict):
            mes = next((normalizar_mesano(v) for k, v in x.items() if k.lower().startswith("mesano")
                        and normalizar_mesano(v)), "")
            folha = next((v for k, v in x.items() if k.lower() in ("numfolha", "numerofolha")
                          and isinstance(v, (int, float))), None)
            if mes and folha is not None:
                achados.append({"mesAno": mes, "numFolha": int(folha), "texto": str(x.get("combo") or "")})
                return
            for v in x.values():
                andar(v)
        elif isinstance(x, list):
            for v in x:
                andar(v)

    andar(o)
    return achados


def nomes_dos_meses(vinculo: str, meses: list[dict]) -> dict:
    """(mesAno, numFolha) -> nome do arquivo, pela mesma regra do robô (core.nomear_holerites)."""
    itens = []
    for m in meses:
        data, desc = extrair_data_desc(m["texto"])
        if data:
            itens.append({"data": data, "descricao": desc, "texto_original": m["texto"], "m": m})
    nomear_holerites(vinculo, itens)
    nomes = {(i["m"]["mesAno"], i["m"]["numFolha"]): i["nome_final"] for i in itens}
    for m in meses:  # sem texto reconhecível: nome provisório, só para o teste
        nomes.setdefault((m["mesAno"], m["numFolha"]), f"{m['mesAno'][3:].replace('/', ' ')} folha {m['numFolha']}.pdf")
    return nomes


def esqueleto(o, chave: str = ""):
    """Formato da resposta para o rede.txt, sem dados pessoais: só valores de mês/folha/ficha/vínculo aparecem."""
    if isinstance(o, dict):
        return {k: esqueleto(v, k) for k, v in list(o.items())[:60]}
    if isinstance(o, list):
        return [esqueleto(o[0], chave), f"... {len(o)} itens"] if o else []
    if any(p in chave.lower() for p in VISIVEIS):
        return o
    if isinstance(o, str):
        return f"<texto {len(o)}{', começa ' + o[:6] if o.startswith('JVBER') else ''}>"
    return f"<{type(o).__name__}>"


def texto_pdf(dados: bytes) -> str:
    try:
        return "".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(dados)).pages)
    except Exception:
        return ""


def conferir_pdf(dados: bytes, mes: datetime) -> str:
    if not dados.startswith(b"%PDF"):
        return "NÃO É PDF"
    texto = texto_pdf(dados)
    if not texto:
        return "PDF não abre"
    sem_acento = "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c)).upper()
    if f"{mes:%m/%Y}" in texto or (MESES[mes.month - 1] in sem_acento and str(mes.year) in texto):
        return "mês confere"
    return "não achei o mês escrito no PDF (abra e confira)"


def limpar(texto: str, login: str, senha: str) -> str:
    """Para o rede.txt: sem senha, sem CPF."""
    for segredo, troca in ((senha, "***SENHA***"), (login, "***CPF***")):
        if segredo:
            texto = texto.replace(segredo, troca)
    return re.sub(r"\d{3}\.?\d{3}\.?\d{3}-?\d{2}", "***", texto)


def baixar_clicando(driver, wait, temp_dir: str, pasta: str, h: dict) -> tuple[bool, float]:
    """Do jeito normal (mesmos passos de automation.baixar_vinculo)."""
    t0 = time.monotonic()
    if not a.selecionar_holerite(driver, wait, h["texto_original"]):
        return False, 0.0
    time.sleep(1)
    driver.set_window_size(600, 800)
    a.clicar_elemento(driver, (By.XPATH, a.XPATH_BTN_IMPRIMIR_HOLERITE), wait)
    ok = a.salvar_download(temp_dir, pasta, h["nome_final"])
    return ok, time.monotonic() - t0


def baixar_de_uma_vez(driver, base: dict, alvos: list[dict], token: str) -> tuple[float, list[dict]]:
    driver.set_script_timeout(180)
    r = driver.execute_async_script(JS_LOTE, base, alvos, token)
    return r["ms"] / 1000, [dict(x, dados=base64.b64decode(x["b64"]) if x.get("b64") else b"") for x in r["res"]]


def ultimo(api: list[dict], fim: str, **campos):
    """Último pedido anotado cuja URL termina em `fim` (e cujo corpo tem esses campos)."""
    for p in reversed(api):
        corpo = json_ou_texto(p.get("corpo", ""))
        if p["url"].split("?")[0].endswith(fim) and all(isinstance(corpo, dict) and corpo.get(k) == v
                                                         for k, v in campos.items()):
            return p
    return None


def main():
    quantidade = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", datefmt="%H:%M:%S")
    login = input("CPF do cliente de teste: ").strip()
    senha = getpass.getpass("Senha (não aparece enquanto digita): ")
    pasta = os.path.join(PASTA_TESTES, f"TESTE LOTE {datetime.now():%d-%m-%Y %H%M}")
    temp_dir = os.path.join(pasta, "_temp")
    os.makedirs(temp_dir, exist_ok=True)
    a.pedir_clique_manual = lambda _: input("Clique em [Holerite] no Chrome do robô e aperte Enter aqui... ")
    rel = [f"Teste de lote pela API: {datetime.now():%d/%m/%Y %H:%M}, {quantidade} de uma vez"]

    def anotar(*linhas):
        rel.extend(limpar(str(l), login, senha) for l in linhas)

    try:
        with a.Navegador(temp_dir) as driver:
            driver.set_page_load_timeout(45)
            wait = WebDriverWait(driver, 30)
            driver.set_window_size(1100, 900)
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": a.JS_ANULA_PRINT + JS_ESCUTA_API})
            a.carregar_pagina(driver, a.URL_PORTAL, max_tentativas=3)
            if not a.fazer_login(driver, wait, login, senha):
                print("O portal recusou o CPF/senha.")
                return
            a.abrir_tela_holerites(driver, wait, login)
            vinculo = a.obter_vinculo(wait)
            holerites, _ = a.ler_lista_holerites(driver, wait)
            if not holerites:
                print("Este vínculo não tem holerites na lista. Tente outro cliente.")
                return
            nomear_holerites(vinculo, holerites)
            h1 = holerites[0]

            ok, seg_clique = baixar_clicando(driver, wait, temp_dir, os.path.join(pasta, "clicando"), h1)
            if not ok:
                print(f"O download normal de {h1['texto_original']} falhou; veja o log acima.")
                return
            time.sleep(1)
            api = driver.execute_script("return window.__api || []")
            token = driver.execute_script("return window.__token || ''")

            anotar("", "== Pedidos de holerite que a página fez ==")
            for p in api:
                anotar(f"  {p['metodo']} {p.get('status')} {p['url']}", f"      corpo: {p.get('corpo', '')[:400]}")
            p_lista, p_pdf = ultimo(api, "/holerites/mesano"), ultimo(api, "/holerites/pdf")
            corpo_pdf = json_ou_texto(p_pdf["corpo"]) if p_pdf else None
            p_hol = ultimo(api, "/holerites", mesAno=corpo_pdf["mesAno"]) if isinstance(corpo_pdf, dict) else None
            for nome, p in (("/holerites/mesano", p_lista), ("/holerites", p_hol), ("/holerites/pdf", p_pdf)):
                if p:
                    anotar("", f"== Formato da resposta de {nome} ==",
                           json.dumps(esqueleto(json_ou_texto(p["resposta"])), ensure_ascii=False, indent=1)[:3000])
            if not (p_lista and p_hol and p_pdf and token):
                falta = [n for n, x in (("lista", p_lista), ("holerite", p_hol), ("pdf", p_pdf), ("token", token)) if not x]
                anotar("", f"== Faltou anotar: {', '.join(falta)} ==")
                print(f"\nNão consegui anotar tudo ({', '.join(falta)}). Me avise: veja {os.path.join(pasta, 'rede.txt')}")
                return

            # Confere se entendi o portal antes de pedir qualquer coisa
            ficha_ok = achar_ficha(json_ou_texto(p_hol["resposta"])) == corpo_pdf.get("numeroFicha")
            pdf_clique = achar_pdf(json_ou_texto(p_pdf["resposta"]))
            meses = meses_da_lista(json_ou_texto(p_lista["resposta"]))
            controle = (corpo_pdf["mesAno"], int(json_ou_texto(p_hol["corpo"]).get("numFolha") or 0))
            anotar("", f"== Conferência: numeroFicha vem de /holerites: {ficha_ok} | PDF achado na resposta: "
                       f"{pdf_clique.startswith(b'%PDF')} | meses na lista: {len(meses)} ==")
            if not (ficha_ok and pdf_clique.startswith(b"%PDF") and meses):
                print(f"\nO portal não respondeu do jeito que eu esperava. Me avise: veja {os.path.join(pasta, 'rede.txt')}")
                return

            # Nomes iguais aos do robô: o "combo" da API é o texto da lista da tela
            nomes = nomes_dos_meses(vinculo, meses)
            mesma_lista = {m["texto"] for m in meses} >= {h["texto_original"] for h in holerites}
            chave = lambda m: (m["mesAno"], m["numFolha"])  # noqa: E731
            alvo_controle = next((m for m in meses if chave(m) == controle), None)
            if alvo_controle is None:
                anotar("", f"== O mês baixado clicando {controle} não está na lista da API ==")
                print(f"\nA lista da API não tem o mês que baixei clicando. Me avise: veja {os.path.join(pasta, 'rede.txt')}")
                return
            alvos = [alvo_controle] + [m for m in meses if chave(m) != controle][:quantidade - 1]
            base = {"url_hol": p_hol["url"], "corpo_hol": json_ou_texto(p_hol["corpo"]),
                    "url_pdf": p_pdf["url"], "corpo_pdf": corpo_pdf}
            print(f"\nPedindo {len(alvos)} holerites de uma vez pela API ({2 * len(alvos)} pedidos juntos)...")
            segundos, respostas = baixar_de_uma_vez(driver, base, alvos, token)

            destino = os.path.join(pasta, f"{len(alvos)} de uma vez")
            os.makedirs(destino, exist_ok=True)
            hashes, confere = set(), 0
            anotar("", f"== Lote: {len(alvos)} holerites ({2 * len(alvos)} pedidos) juntos em {segundos:.1f} s ==")
            for alvo, r in zip(alvos, respostas):
                mes = datetime.strptime(alvo["mesAno"], "%d/%m/%Y")
                situacao = conferir_pdf(r["dados"], mes) if r["dados"] else r.get("erro", "sem resposta")
                if r["dados"].startswith(b"%PDF"):
                    with open(os.path.join(destino, nomes[chave(alvo)]), "wb") as f:
                        f.write(r["dados"])
                    hashes.add(hashlib.sha256(r["dados"]).hexdigest())
                confere += situacao == "mês confere"
                anotar(f"  {alvo['texto'] or alvo['mesAno']} -> {nomes[chave(alvo)]}: {situacao} ({len(r['dados']) // 1024} KB)")

            with open(os.path.join(pasta, "clicando", h1["nome_final"]), "rb") as f:
                igual = texto_pdf(respostas[0]["dados"]) == texto_pdf(f.read()) != ""
            print("\n================ RESULTADO ================")
            print(f"Clicando (jeito atual): {seg_clique:.1f} s por holerite")
            print(f"De uma vez pela API: {len(alvos)} holerites em {segundos:.1f} s ({segundos / len(alvos):.1f} s por holerite)")
            print(f"PDFs válidos: {len(hashes)} de {len(alvos)} | todos diferentes: {'sim' if len(hashes) == len(alvos) else 'NÃO'}")
            print(f"Mês escrito no PDF confere: {confere} de {len(alvos)}")
            print(f"Mesmo mês pela API e clicando, mesmo conteúdo: {'sim' if igual else 'NÃO (abra os dois e compare)'}")
            print(f"Lista de meses da API = lista da tela: {'sim' if mesma_lista else 'NÃO'} ({len(meses)} itens)")
            print(f"Arquivos: {pasta}")
    except Exception as e:
        anotar("", f"== ERRO: {a.resumo_erro(e)} ==")
        print(f"Erro: {a.resumo_erro(e)}")
    finally:
        with open(os.path.join(pasta, "rede.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(rel) + "\n")
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
