"""Checagem das regras de nome/data/pasta, da retomada pelo checklist e do freio do portal. Rode: python test_core.py"""

import logging
import os
import tempfile
import threading
import time
from datetime import datetime

import automation
from core import (VALIDADE_CHECKLIST, carregar_checklist, extrair_data_desc, itens_mesano, ler_credenciais,
                  nomear_holerites, pasta_do_cliente, salvar_checklist, sanitizar_nome_pasta, texto_lista,
                  vinculo_completo)


def item(texto):
    data, desc = extrair_data_desc(texto)
    return {"data": data, "descricao": desc, "texto_original": texto}


def nomes(vinculo, textos):
    hs = [item(t) for t in textos]
    nomear_holerites(vinculo, hs)
    return [h["nome_final"] for h in hs]


def test_extrair_data_desc():
    assert extrair_data_desc("03/2024 - Folha Normal") == (datetime(2024, 3, 1), "Folha Normal")
    assert extrair_data_desc("03/2024") == (datetime(2024, 3, 1), "Normal")
    assert extrair_data_desc("03/2024 - A - B") == (datetime(2024, 3, 1), "A - B")
    assert extrair_data_desc("13/2024 - 13º") == (None, None)
    assert extrair_data_desc("") == (None, None)


def test_nomear_holerites():
    assert nomes("01", ["03/2024 - Normal"]) == ["03 01 2024.pdf"]
    # vários no mês: sufixo na ordem (data, texto), não na ordem do portal
    assert nomes("02", ["03/2024 - Normal", "03/2024 - Complementar"]) == ["03 02 2024 [01].pdf", "03 02 2024 [02].pdf"]
    # rescisão: 1ª sem número, 2ª [02]; e a contagem do mês inclui rescisões (normal ganha [01])
    assert nomes("01", ["05/2023 - Rescisão", "05/2023 - Normal", "05/2023 - RESCISAO compl"]) == [
        "05 01 2023 [01].pdf", "05 01 2023 [Rescisao].pdf", "05 01 2023 [Rescisao] [02].pdf"]
    # ordena por data antes de nomear
    assert nomes("01", ["02/2024 - x", "01/2024 - x"]) == ["01 01 2024.pdf", "02 01 2024.pdf"]


def test_sanitizar_e_credenciais():
    assert sanitizar_nome_pasta(' JOSÉ  da/Silva: "X" ') == "JOSE daSilva X"
    assert ler_credenciais("# comentário\n111;a\n\n222,b\n333\tc\nsem_senha;\n") == [
        {"login": "111", "password": "a"}, {"login": "222", "password": "b"}, {"login": "333", "password": "c"}]


def test_pasta_do_cliente():
    with tempfile.TemporaryDirectory() as raiz:
        hoje = os.path.join(raiz, "27-10-2026")
        os.makedirs(os.path.join(raiz, "20-10-2026", "FULANO"))
        os.makedirs(os.path.join(raiz, "CONCLUIDOS", "CICLANO"))
        os.makedirs(hoje)
        assert pasta_do_cliente(hoje, "FULANO") == os.path.join(raiz, "20-10-2026")  # retoma onde parou
        assert pasta_do_cliente(hoje, "CICLANO") == hoje  # CONCLUIDOS não conta
        assert pasta_do_cliente(hoje, "NOVO") == hoje


def test_checklist_retomada():
    with tempfile.TemporaryDirectory() as base:
        nome = "CLIENTE_TESTE_ROBO_XYZ"  # nome que não existe no Drive
        path_cli = os.path.join(base, nome)
        pasta_v = os.path.join(path_cli, "Vínculo 01")
        os.makedirs(pasta_v)
        assert carregar_checklist(path_cli) == {"holerites": {}, "retratos": {}}  # 1ª vez: verifica tudo

        hs = [item("03/2024 - Normal"), item("04/2024 - Normal")]
        nomear_holerites("01", hs)
        for h in hs:
            h["ok"] = True
            open(os.path.join(pasta_v, h["nome_final"]), "w").close()
        salvar_checklist(path_cli, {"holerites": {
            "01": {"lido_em": datetime.now().isoformat(timespec="seconds"), "itens": hs},
            "02": {"lido_em": None, "itens": []}},  # lista não abriu
            "retratos": {"01": True, "02": False}})

        estado = carregar_checklist(path_cli)
        v01 = estado["holerites"]["01"]
        assert vinculo_completo(base, nome, "01", v01)  # retomada pula o 01
        assert not vinculo_completo(base, nome, "02", estado["holerites"]["02"])  # lista que não abriu: verifica
        txt = open(os.path.join(path_cli, "_CHECKLIST.txt"), encoding="utf-8").read()
        assert "Retratos Funcionais  (1/2)" in txt and "[ ] Vínculo 02  ->  02.pdf" in txt

        os.remove(os.path.join(pasta_v, hs[0]["nome_final"]))
        assert not vinculo_completo(base, nome, "01", v01)  # PDF sumiu: verifica de novo
        open(os.path.join(pasta_v, hs[0]["nome_final"]), "w").close()
        v01["lido_em"] = (datetime.now() - VALIDADE_CHECKLIST - VALIDADE_CHECKLIST / 7).isoformat()
        assert not vinculo_completo(base, nome, "01", v01)  # checklist velho: pode ter holerite novo

        with open(os.path.join(path_cli, "_checklist.json"), "w") as f:
            f.write('{"holerites": {"01"')  # PC desligou no meio da gravação
        assert carregar_checklist(path_cli) == {"holerites": {}, "retratos": {}}


def test_freio_do_portal():
    a = automation
    logging.disable(logging.CRITICAL)
    pausas_reais, a.PAUSAS_BLOQUEIO_S = a.PAUSAS_BLOQUEIO_S, (0.3, 0.6)
    a.preparar_execucao()
    r = a.Ritmo(0.1)

    t0 = time.monotonic()
    for _ in range(3):
        r.aguardar()
    assert 0.2 <= time.monotonic() - t0 < 0.35  # espaçados: 0s, 0.1s, 0.2s

    # 8 navegadores derrubados juntos = 1 pausa só, não 8 degraus
    ts = [threading.Thread(target=a.pausar_portal, args=("x",)) for _ in range(8)]
    for t in ts: t.start()
    for t in ts: t.join()
    assert a._nivel_pausa == 1
    t0 = time.monotonic()
    r.aguardar()
    assert 0.25 <= time.monotonic() - t0 < 0.45  # ninguém passa durante a pausa

    a.pausar_portal("x")  # caiu de novo depois da pausa: sobe um degrau
    assert a._nivel_pausa == 2
    a.portal_respondeu()  # portal voltou: escada recomeça
    assert a._nivel_pausa == 0

    a._pausa_ate, a._nivel_pausa = 0.0, len(a.PAUSAS_BLOQUEIO_S)  # escada esgotada: para tudo
    a.pausar_portal("x")
    assert a.shutdown_event.is_set() and a.motivo_parada
    try:
        r.aguardar()
        assert False, "deveria ter parado"
    except a.Interrompido:
        pass

    a.PAUSAS_BLOQUEIO_S = pausas_reais
    a.preparar_execucao()
    logging.disable(logging.NOTSET)


def test_itens_mesano():
    # formato real de /holerites/mesano (teste de 11/11/2026)
    resposta = [{"numeroFolha": 1.0, "mesAno": "01/10/2026", "tipoFolha": "NORMAL",
                 "combo": "10/2026 - Folha Normal  Outubro/2026"},
                {"numeroFolha": 2.0, "mesAno": "01/04/2026", "tipoFolha": "NORMAL",
                 "combo": "04/2026 - Folha Normal Abril/2026 (Complementar)"},
                {"mesAno": "01/03/2026"}]  # incompleto: ignorado
    assert itens_mesano(resposta) == {
        "10/2026 - Folha Normal Outubro/2026": {"mesAno": "01/10/2026", "numFolha": 1},
        "04/2026 - Folha Normal Abril/2026 (Complementar)": {"mesAno": "01/04/2026", "numFolha": 2}}
    assert itens_mesano({"erro": "x"}) == {} and itens_mesano(None) == {}
    assert texto_lista(" 10/2026 -  Folha\nNormal ") == "10/2026 - Folha Normal"


def test_baixar_vinculo_api_e_tela():
    """Pela API em lotes quando dá; se a API falha ou não tem o mês, pela tela. Bloqueio pausa o portal 1x por lote."""
    a = automation
    logging.disable(logging.CRITICAL)
    textos = ["10/2026 - Folha Normal Outubro/2026", "09/2026 - Folha Normal Setembro/2026",
              "08/2026 - Folha Normal Agosto/2026", "07/2026 - Folha Normal Julho/2026"]
    api = {"url": "x", "matricula": "1", "vinculo": "88", "numPensionista": None, "itens": {
        textos[0]: {"mesAno": "01/10/2026", "numFolha": 1},   # API entrega
        textos[1]: {"mesAno": "01/09/2026", "numFolha": 1},   # API responde 503
        textos[3]: {"mesAno": "01/07/2026", "numFolha": 1}}}  # API entrega; agosto nem está na API
    clicados, pausas, lotes = [], [], []

    def api_falsa(d, api, alvos):
        lotes.append(len(alvos))
        return [(b"", "/holerites respondeu 503", 503) if al["mesAno"] == "01/09/2026"
                else (f"%PDF-1.4 {al['mesAno']}".encode(), "", 200) for al in alvos]

    def salvar_falso(temp, dest, nome_final):
        os.makedirs(dest, exist_ok=True)
        open(os.path.join(dest, nome_final), "wb").close()
        return True

    class DriverFalso:
        def set_window_size(self, *x): pass
        def execute_script(self, *x): pass

    trocas = {
        "ler_lista_holerites": lambda d, w: ([item(t) for t in textos], True),
        "dados_api": lambda d, v: api if v == "88" else None,
        "baixar_pdfs_api": api_falsa,
        "selecionar_holerite": lambda d, w, texto: clicados.append(texto) or True,
        "clicar_elemento": lambda *x: None,
        "salvar_download": salvar_falso,
        "pausar_portal": pausas.append,
        "RITMO_API": a.Ritmo(0), "RITMO_PORTAL": a.Ritmo(0),
    }
    originais = {k: getattr(a, k) for k in [*trocas, "holerites_por_vez"]}
    try:
        for k, v in trocas.items():
            setattr(a, k, v)
        for por_vez, lotes_esperados in ((5, [3]), (2, [2, 1]), (1, [1, 1, 1])):
            a.holerites_por_vez = por_vez
            clicados.clear(), pausas.clear(), lotes.clear()
            with tempfile.TemporaryDirectory() as base:
                nome = "CLIENTE_TESTE_ROBO_XYZ"
                estado = {"holerites": {}, "retratos": {}}
                erros = a.baixar_vinculo(DriverFalso(), None, base, base, nome, "88", estado)
                assert erros == 0
                assert lotes == lotes_esperados, (por_vez, lotes)  # julho, setembro e outubro pela API
                assert clicados == [textos[2], textos[1]]  # agosto (fora da API) e setembro (API falhou), nessa ordem
                assert pausas == ["/holerites respondeu 503"]  # uma pausa só
                with open(os.path.join(base, nome, "Vínculo 88", "10 88 2026.pdf"), "rb") as f:
                    assert f.read() == b"%PDF-1.4 01/10/2026"  # cada PDF no nome do seu mês
                with open(os.path.join(base, nome, "Vínculo 88", "07 88 2026.pdf"), "rb") as f:
                    assert f.read() == b"%PDF-1.4 01/07/2026"
                assert all(h["ok"] for h in estado["holerites"]["88"]["itens"])
                assert carregar_checklist(os.path.join(base, nome))["holerites"]["88"]["lido_em"]
    finally:
        for k, v in originais.items():
            setattr(a, k, v)
        logging.disable(logging.NOTSET)


def test_progresso_ignora_interrompidos():
    a = automation
    logging.disable(logging.CRITICAL)

    def worker_falso(cred, pasta_dia):  # sem portal, sem Chrome, sem Drive
        if cred["login"] == "senha_errada":
            a.registrar_falha(cred)
            return None
        if cred["login"] == "aperta_parar":
            a.shutdown_event.set()
        a.checar_parada()
        return os.path.join(pasta_dia, cred["login"]), 0

    worker_real, a.processar_login_worker = a.processar_login_worker, worker_falso
    a.preparar_execucao()
    progresso = []
    creds = [{"login": l, "password": "x"} for l in ("ok", "senha_errada", "aperta_parar", "na_fila")]
    a.executar_lote(creds, tempfile.gettempdir(), 1, False, lambda feitos, total: progresso.append(feitos))
    assert progresso == [1, 2], progresso  # os 2 interrompidos não contam como finalizados

    a.processar_login_worker = worker_real
    a.preparar_execucao()
    logging.disable(logging.NOTSET)


if __name__ == "__main__":
    for nome, f in list(globals().items()):
        if nome.startswith("test_"):
            f()
    print("OK")
