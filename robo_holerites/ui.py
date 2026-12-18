"""Interface CustomTkinter (cockpit em 2 colunas): fila de servidores à esquerda, KPIs e console à direita."""

import logging
import os
import threading
from tkinter import filedialog, messagebox
from typing import Optional

import customtkinter as ctk

import automation
from core import abortar_desligamento, agendar_desligamento, esperar_drive_sincronizar, ler_credenciais

ACCENT = "#10b981"        # Esmeralda moderno
ACCENT_HOVER = "#059669"
DANGER = "#e11d48"        # Rose/Carmesim moderno
DANGER_HOVER = ("#ffe4e6", "#4c0519")

# Cores do badge de status no topo
STATUS_OK = {"fg_color": ("#e6fcf5", "#064e3b"), "text_color": ("#059669", "#34d399")}
STATUS_INFO = {"fg_color": ("#dbeafe", "#172554"), "text_color": ("#2563eb", "#60a5fa")}
STATUS_ERRO = {"fg_color": ("#ffe4e6", "#4c0519"), "text_color": ("#e11d48", "#f43f5e")}


class TextHandler(logging.Handler):
    """Redireciona logs (de qualquer thread) para o console da janela."""

    def __init__(self, text_widget):
        super().__init__()
        self.text_widget = text_widget

    def emit(self, record):
        msg = self.format(record)

        def append():
            try:
                self.text_widget.configure(state="normal")
                self.text_widget.insert("end", msg + "\n")
                self.text_widget.see("end")
                self.text_widget.configure(state="disabled")
            except Exception:
                pass

        try:
            self.text_widget.after(0, append)  # a escrita em si roda na thread da interface
        except Exception:
            pass  # janela já fechada: um log nunca pode derrubar o worker que está fechando o Chrome


class HoleriteApp:
    def __init__(self, root: ctk.CTk):
        self.root = root
        self.root.title("SEPLAG MT - Robô de Holerites Pro v2.5")
        self.root.geometry("1140x740")
        self.root.minsize(1020, 680)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        # Estado da Aplicação
        self.credentials_list: list[dict] = []
        self.password_visible = False
        self.total_sucessos = 0
        self.enviar_drive = True
        self.thread: Optional[threading.Thread] = None
        self.desligar_cancelado = threading.Event()

        # Grid Principal: TopBar (row 0), Corpo (row 1) = Sidebar fixa (col 0) + Dashboard expansível (col 1)
        self.root.grid_columnconfigure(0, weight=0)
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=0)
        self.root.grid_rowconfigure(1, weight=1)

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

        brand_box = ctk.CTkFrame(topbar, fg_color="transparent")
        brand_box.grid(row=0, column=0, padx=(18, 10), pady=8, sticky="w")

        ctk.CTkLabel(
            brand_box, text="BOT", font=ctk.CTkFont(size=10, weight="bold"),
            fg_color=(ACCENT, ACCENT), text_color="#ffffff", corner_radius=4, padx=6, pady=2
        ).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(brand_box, text="SEPLAG MT", font=ctk.CTkFont(size=16, weight="bold")).pack(side="left")
        ctk.CTkLabel(
            brand_box, text="AUTOMAÇÃO PRO v2.5", font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("gray50", "gray50")
        ).pack(side="left", padx=(8, 0))

        controls_box = ctk.CTkFrame(topbar, fg_color="transparent")
        controls_box.grid(row=0, column=2, padx=18, pady=8, sticky="e")

        self.badge_status = ctk.CTkLabel(
            controls_box, text="● AGUARDANDO COMANDOS", font=ctk.CTkFont(size=11, weight="bold"),
            corner_radius=12, padx=12, pady=4, **STATUS_OK
        )
        self.badge_status.pack(side="left", padx=(0, 14))

        self.theme_switch = ctk.CTkSwitch(
            controls_box, text="Modo Escuro", command=self.toggle_theme, font=ctk.CTkFont(size=12)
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
        sidebar.grid_rowconfigure(2, weight=1)  # Lista de credenciais expande

        # --- SEÇÃO A: CONFIGURAÇÕES BÁSICAS ---
        card_cfg = ctk.CTkFrame(sidebar, corner_radius=10, fg_color=("#ffffff", "#1e293b"))
        card_cfg.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 8))
        card_cfg.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            card_cfg, text="CONFIGURAÇÕES DE EXECUÇÃO", font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("gray50", "gray40")
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 4))

        # Pasta de Destino
        dir_box = ctk.CTkFrame(card_cfg, fg_color="transparent")
        dir_box.grid(row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(2, 8))
        dir_box.grid_columnconfigure(0, weight=1)

        self.entry_dir = ctk.CTkEntry(dir_box, height=32, font=ctk.CTkFont(size=11))
        self.entry_dir.insert(0, os.path.join(os.path.expanduser("~"), "Desktop", "Holerites"))
        self.entry_dir.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        ctk.CTkButton(
            dir_box, text="Alterar", width=70, height=32, font=ctk.CTkFont(size=11, weight="bold"),
            command=self.selecionar_pasta
        ).grid(row=0, column=1)

        # Navegadores Simultâneos (Segmented)
        workers_box = ctk.CTkFrame(card_cfg, fg_color="transparent")
        workers_box.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 10))

        ctk.CTkLabel(workers_box, text="Navegadores em paralelo:", font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 10))

        self.seg_workers = ctk.CTkSegmentedButton(
            workers_box, values=["1x", "2x", "3x", "5x", "8x"], height=28, font=ctk.CTkFont(size=11, weight="bold")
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
            row_indiv, text="Ver", width=46, height=32, font=ctk.CTkFont(size=11), fg_color="transparent",
            border_width=1, border_color=("gray70", "gray50"), command=self.toggle_pass_visibility
        )
        self.btn_eye.pack(side="left")

        ctk.CTkButton(
            tab_indiv, text="+ Adicionar à Fila de Execução", height=32, font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self.add_single_credential
        ).pack(fill="x")

        # Aba 2: Em Massa (Colar vários)
        self.txt_bulk = ctk.CTkTextbox(tab_bulk, height=54, font=ctk.CTkFont(family="Consolas", size=11))
        self.txt_bulk.pack(fill="both", expand=True, pady=(0, 4))
        self.txt_bulk.insert("1.0", "# Cole aqui no formato:\n00011122233;senha123\n44455566677;senha456")

        ctk.CTkButton(
            tab_bulk, text="Processar e Adicionar Todos em Lote", height=28, font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=("#2563eb", "#3b82f6"), command=self.add_bulk_credentials
        ).pack(fill="x")

        # --- SEÇÃO C: LISTA DE SERVIDORES NA FILA ---
        list_header = ctk.CTkFrame(sidebar, fg_color="transparent")
        list_header.grid(row=2, column=0, sticky="new", padx=16, pady=(8, 4))

        self.lbl_list_count = ctk.CTkLabel(
            list_header, text="SERVIDORES NA FILA: 0", font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("gray50", "gray40")
        )
        self.lbl_list_count.pack(side="left")

        ctk.CTkButton(
            list_header, text="Limpar Fila", width=70, height=22, font=ctk.CTkFont(size=10), fg_color="transparent",
            text_color=("gray40", "gray60"), hover_color=DANGER_HOVER, command=self.clear_credentials
        ).pack(side="right")

        self.scroll_creds = ctk.CTkScrollableFrame(sidebar, corner_radius=8, fg_color=("#ffffff", "#1e293b"))
        self.scroll_creds.grid(row=3, column=0, sticky="nsew", padx=14, pady=(0, 10))
        self._render_credentials_list()

        # --- SEÇÃO D: BOTÕES DE DISPARO DA SIDEBAR ---
        actions_box = ctk.CTkFrame(sidebar, fg_color="transparent")
        actions_box.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 14))

        self.chk_drive = ctk.CTkCheckBox(
            actions_box, text="Enviar para o Drive (e copiar para CONCLUIDOS) ao terminar cada cliente",
            font=ctk.CTkFont(size=11)
        )
        self.chk_drive.select()
        self.chk_drive.pack(anchor="w", pady=(0, 6))

        self.chk_desligar = ctk.CTkCheckBox(
            actions_box, text="Desligar o PC ao terminar (depois de sincronizar o Drive)", font=ctk.CTkFont(size=11)
        )
        self.chk_desligar.pack(anchor="w", pady=(0, 8))

        self.btn_iniciar = ctk.CTkButton(
            actions_box, text="▶  INICIAR DOWNLOADS", height=44, font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self.start_thread
        )
        self.btn_iniciar.pack(fill="x", pady=(0, 6))

        self.btn_parar = ctk.CTkButton(
            actions_box, text="■  PARAR EXECUÇÃO", height=34, font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="transparent", border_width=1, border_color=DANGER, text_color=DANGER,
            hover_color=DANGER_HOVER, state="disabled", command=self.stop_process
        )
        self.btn_parar.pack(fill="x")

    # --------------------------------------------------------------------------
    # 3. COLUNA DIREITA (CENTRO DE OPERAÇÕES & LOGS)
    # --------------------------------------------------------------------------
    def _build_dashboard(self):
        dashboard = ctk.CTkFrame(self.root, corner_radius=0, fg_color=("gray95", "#020617"))
        dashboard.grid(row=1, column=1, sticky="nsew", padx=0, pady=0)
        dashboard.grid_columnconfigure(0, weight=1)
        dashboard.grid_rowconfigure(2, weight=1)  # O terminal expande e preenche a altura total

        # --- SEÇÃO 1: CARTÕES DE MÉTRICAS (KPIs) ---
        kpi_frame = ctk.CTkFrame(dashboard, fg_color="transparent")
        kpi_frame.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 10))
        kpi_frame.grid_columnconfigure((0, 1, 2, 3), weight=1)

        kpis = [  # (título, valor inicial, cor do valor, padx)
            ("SERVIDORES", "0", None, (0, 6)),
            ("CONCLUÍDOS", "0", ("#059669", "#10b981"), 3),
            ("FALHAS", "0", ("#e11d48", "#f43f5e"), 3),
            ("TAXA SUCESSO", "100%", ("#2563eb", "#60a5fa"), (6, 0)),
        ]
        valores = []
        for col, (titulo, valor, cor, padx) in enumerate(kpis):
            card = ctk.CTkFrame(kpi_frame, corner_radius=10, fg_color=("#ffffff", "#0f172a"))
            card.grid(row=0, column=col, sticky="ew", padx=padx)
            ctk.CTkLabel(card, text=titulo, font=ctk.CTkFont(size=10, weight="bold"),
                         text_color=("gray50", "gray40")).pack(pady=(10, 0))
            lbl = ctk.CTkLabel(card, text=valor, font=ctk.CTkFont(size=24, weight="bold"), text_color=cor)
            lbl.pack(pady=(0, 10))
            valores.append(lbl)
        self.lbl_kpi_total, self.lbl_kpi_success, self.lbl_kpi_fail, self.lbl_kpi_rate = valores

        # --- SEÇÃO 2: BARRA DE PROGRESSO COM STATUS DESCRITIVO ---
        prog_box = ctk.CTkFrame(dashboard, corner_radius=10, fg_color=("#ffffff", "#0f172a"))
        prog_box.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
        prog_box.grid_columnconfigure(0, weight=1)

        prog_top_row = ctk.CTkFrame(prog_box, fg_color="transparent")
        prog_top_row.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        prog_top_row.grid_columnconfigure(0, weight=1)

        self.lbl_prog_title = ctk.CTkLabel(prog_top_row, text="Progresso Geral: 0%", font=ctk.CTkFont(size=12, weight="bold"))
        self.lbl_prog_title.pack(side="left")

        self.lbl_prog_detail = ctk.CTkLabel(
            prog_top_row, text="Aguardando início", font=ctk.CTkFont(size=11), text_color=("gray50", "gray50")
        )
        self.lbl_prog_detail.pack(side="right")

        self.prog_bar = ctk.CTkProgressBar(prog_box, height=8, corner_radius=4, progress_color=ACCENT)
        self.prog_bar.set(0)
        self.prog_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

        # --- SEÇÃO 3: TERMINAL DE LOGS ---
        term_card = ctk.CTkFrame(dashboard, corner_radius=10, fg_color=("#ffffff", "#090d16"))
        term_card.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 14))
        term_card.grid_columnconfigure(0, weight=1)
        term_card.grid_rowconfigure(1, weight=1)

        term_header = ctk.CTkFrame(term_card, fg_color=("gray90", "#0e1422"), height=36, corner_radius=6)
        term_header.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))

        ctk.CTkLabel(
            term_header, text="● CONSOLE DE OPERAÇÕES EM TEMPO REAL",
            font=ctk.CTkFont(family="Consolas", size=11, weight="bold"), text_color=("#059669", "#34d399")
        ).pack(side="left", padx=10)

        ctk.CTkButton(
            term_header, text="Copiar Logs", width=80, height=24, font=ctk.CTkFont(size=10, weight="bold"),
            fg_color="transparent", border_width=1, border_color=("gray70", "gray60"),
            command=self.copy_logs_to_clipboard
        ).pack(side="right", padx=(4, 8))

        ctk.CTkButton(
            term_header, text="Limpar", width=60, height=24, font=ctk.CTkFont(size=10), fg_color="transparent",
            text_color=("gray40", "gray60"), command=self.clear_logs
        ).pack(side="right")

        self.txt_log = ctk.CTkTextbox(
            term_card, corner_radius=6, font=ctk.CTkFont(family="Consolas", size=12),
            fg_color=("#f8fafc", "#050811"), text_color=("#0f172a", "#cbd5e1"), wrap="word"
        )
        self.txt_log.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self.txt_log.configure(state="disabled")

    # --------------------------------------------------------------------------
    # LOGS & HELPERS
    # --------------------------------------------------------------------------
    def _setup_logging(self):
        text_handler = TextHandler(self.txt_log)
        text_handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%H:%M:%S"))
        logger = logging.getLogger()
        logger.setLevel(logging.INFO)
        logger.handlers.clear()
        logger.addHandler(text_handler)
        logging.info("Sistema inicializado. Pronto para iniciar operações.")

    def toggle_theme(self):
        ctk.set_appearance_mode("dark" if self.theme_switch.get() == 1 else "light")

    def toggle_pass_visibility(self):
        self.password_visible = not self.password_visible
        self.entry_pass.configure(show="" if self.password_visible else "*")
        self.btn_eye.configure(text="Ocultar" if self.password_visible else "Ver")

    def selecionar_pasta(self):
        path = filedialog.askdirectory()
        if path:
            self.entry_dir.delete(0, "end")
            self.entry_dir.insert(0, path)
            logging.info(f"Diretório alterado para: {path}")

    def add_single_credential(self):
        login = self.entry_login.get().strip()
        senha = self.entry_pass.get().strip()
        if not login or not senha:
            messagebox.showwarning("Atenção", "Preencha Login/CPF e Senha.")
            return
        self.credentials_list.append({"login": login, "password": senha})
        self.entry_login.delete(0, "end")
        self.entry_pass.delete(0, "end")
        self._refresh_list()
        logging.info(f"Servidor adicionado: {login}")

    def add_bulk_credentials(self):
        novos = ler_credenciais(self.txt_bulk.get("1.0", "end"))
        if not novos:
            messagebox.showwarning("Aviso", "Não achei nenhum login com senha no texto.\n"
                                            "Pode colar a lista do escritório, a mensagem do WhatsApp ou as colunas do Excel.")
            return
        self.credentials_list.extend(novos)
        self._refresh_list()
        self.tab_creds.set("Cadastro Individual")
        logging.info(f"Importação em massa concluída: {len(novos)} servidores cadastrados.")
        messagebox.showinfo("Sucesso", f"{len(novos)} servidores foram adicionados com sucesso!")

    def remove_credential(self, index: int):
        if 0 <= index < len(self.credentials_list):
            removido = self.credentials_list.pop(index)
            self._refresh_list()
            logging.info(f"Servidor removido: {removido['login']}")

    def clear_credentials(self):
        if self.credentials_list and messagebox.askyesno("Confirmar", "Deseja limpar todos os servidores da fila?"):
            self.credentials_list.clear()
            self._refresh_list()
            logging.info("Lista de servidores limpa.")

    def _refresh_list(self):
        self._render_credentials_list()
        self._update_kpis()

    def _render_credentials_list(self):
        for widget in self.scroll_creds.winfo_children():
            widget.destroy()

        self.lbl_list_count.configure(text=f"SERVIDORES NA FILA: {len(self.credentials_list)}")

        if not self.credentials_list:
            ctk.CTkLabel(
                self.scroll_creds, text="Nenhum servidor cadastrado.\nUse os campos acima para adicionar.",
                text_color=("gray50", "gray50"), font=ctk.CTkFont(size=11, slant="italic")
            ).pack(pady=24)
            return

        for idx, cred in enumerate(self.credentials_list):
            row = ctk.CTkFrame(self.scroll_creds, fg_color=("gray95", "#111827"), corner_radius=6)
            row.pack(fill="x", pady=2, padx=2)

            ctk.CTkLabel(row, text=f"{idx + 1:02d}", font=ctk.CTkFont(size=10, weight="bold"),
                         text_color=("gray50", "gray40"), width=24).pack(side="left", padx=(6, 2))
            ctk.CTkLabel(row, text=cred["login"],
                         font=ctk.CTkFont(family="Consolas", size=11, weight="bold")).pack(side="left", padx=4)
            ctk.CTkLabel(row, text="••••••", font=ctk.CTkFont(size=10),
                         text_color=("gray40", "gray60")).pack(side="left", padx=4)
            ctk.CTkButton(
                row, text="✕", width=24, height=22, font=ctk.CTkFont(size=10, weight="bold"), fg_color="transparent",
                text_color=DANGER, hover_color=DANGER_HOVER, command=lambda i=idx: self.remove_credential(i)
            ).pack(side="right", padx=6, pady=2)

    def _update_kpis(self):
        falhas = len(automation.logins_falhos)
        sucessos = self.total_sucessos
        self.lbl_kpi_total.configure(text=str(len(self.credentials_list)))
        self.lbl_kpi_success.configure(text=str(sucessos))
        self.lbl_kpi_fail.configure(text=str(falhas))
        processados = sucessos + falhas
        self.lbl_kpi_rate.configure(text=f"{int(sucessos / processados * 100)}%" if processados else "100%")

    def copy_logs_to_clipboard(self):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.txt_log.get("1.0", "end"))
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
    def on_close(self):
        """Fechar a janela no meio da execução para os workers (e fecha os Chromes) em vez de deixá-los
        rodando escondidos até o fim da fila."""
        if self.thread and self.thread.is_alive():
            if not messagebox.askyesno("Confirmar", "Há downloads em andamento. Deseja parar tudo e sair?"):
                return
        automation.shutdown_event.set()
        self.root.destroy()

    def stop_process(self):
        if messagebox.askyesno("Confirmar", "Deseja parar todos os downloads em andamento?"):
            logging.warning("Interrupção solicitada! Aguardando encerramento dos navegadores...")
            automation.shutdown_event.set()
            self.badge_status.configure(text="■ INTERROMPENDO...", **STATUS_ERRO)
            # INICIAR só volta em _on_process_finished: iniciar agora religaria os workers que estão saindo
            self.btn_parar.configure(state="disabled")

    def start_thread(self):
        if not self.credentials_list:
            messagebox.showerror("Erro", "Adicione pelo menos uma credencial na lista antes de iniciar.")
            return

        base_dir = self.entry_dir.get().strip()
        try:
            max_w = int(self.seg_workers.get().replace("x", ""))
        except ValueError:
            max_w = 3

        automation.preparar_execucao()
        self.total_sucessos = 0
        self.enviar_drive = bool(self.chk_drive.get())  # vale para a execução inteira
        self._update_kpis()

        self.btn_iniciar.configure(state="disabled")
        self.btn_parar.configure(state="normal")
        self.badge_status.configure(text="● EXECUTANDO DOWNLOADS", **STATUS_INFO)
        self.prog_bar.set(0)
        self.lbl_prog_title.configure(text="Progresso Geral: 0%")
        self.lbl_prog_detail.configure(text=f"Processando com {max_w} instâncias ativas...")
        self.clear_logs()

        self.thread = threading.Thread(
            target=self.run_process,
            args=(list(self.credentials_list), base_dir, max_w, self.enviar_drive),
            daemon=True,
        )
        self.thread.start()

    def run_process(self, creds: list[dict], base_dir: str, max_workers: int, enviar_drive: bool):
        automation.executar_lote(
            creds, base_dir, max_workers, enviar_drive,
            ao_progredir=lambda feitos, total: self.root.after(0, self._on_progress_update, feitos, total),
        )
        self.root.after(0, self._on_process_finished)

    def _on_progress_update(self, concluidos: int, total: int):
        progress = concluidos / total if total else 1.0
        self.prog_bar.set(progress)
        self.lbl_prog_title.configure(text=f"Progresso Geral: {int(progress * 100)}%")
        self.lbl_prog_detail.configure(text=f"{concluidos} de {total} servidores finalizados")
        self.total_sucessos = max(0, concluidos - len(automation.logins_falhos))
        self._update_kpis()

    def _on_process_finished(self):
        self.btn_iniciar.configure(state="normal")
        self.btn_parar.configure(state="disabled")
        com_erro = automation.clientes_com_erro

        if automation.shutdown_event.is_set():
            self.badge_status.configure(text="■ INTERROMPIDO", **STATUS_ERRO)
            self.lbl_prog_detail.configure(text=automation.motivo_parada or "Execução parada pelo usuário.")
            return

        self.badge_status.configure(text="✔ OPERAÇÃO CONCLUÍDA", **STATUS_OK)
        if com_erro:
            self.lbl_prog_detail.configure(text=f"{len(com_erro)} cliente(s) com erro ficaram no computador.")
        else:
            self.lbl_prog_detail.configure(text="Todos os holerites foram verificados e salvos.")

        if self.chk_desligar.get():
            self._iniciar_desligamento()
        elif com_erro:
            messagebox.showwarning(
                "Concluído com pendências",
                f"{len(com_erro)} cliente(s) tiveram erro e NÃO foram enviados ao Drive "
                f"(continuam na pasta de destino):\n\n" + "\n".join(com_erro) +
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
        self.badge_status.configure(text="⏻ AGUARDANDO DRIVE P/ DESLIGAR", **STATUS_INFO)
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
        if cancelado.is_set():
            return

        agendar_desligamento(60)
        if cancelado.is_set():  # cancelou no meio do agendamento
            abortar_desligamento()
            return
        logging.warning("Drive sincronizado. O PC vai desligar em 60 segundos — clique em CANCELAR DESLIGAMENTO para impedir.")

    def cancelar_desligamento(self):
        self.desligar_cancelado.set()
        abortar_desligamento()  # desfaz se já agendou
        logging.info("Desligamento cancelado.")
        self._restaurar_botoes()

    def _restaurar_botoes(self):
        self.btn_iniciar.configure(state="normal")
        self.btn_parar.configure(state="disabled", text="■  PARAR EXECUÇÃO", command=self.stop_process)
        self.badge_status.configure(text="✔ OPERAÇÃO CONCLUÍDA", **STATUS_OK)
