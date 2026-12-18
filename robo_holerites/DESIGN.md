# DESIGN.md: painel do Robô de Holerites

Como o painel web (`web.html`) deve parecer e se comportar. Quem mexer na interface, pessoa ou agente de IA,
segue este arquivo. Os valores exatos moram no `:root` do `web.html`; se mudar um, mude aqui também.

## Visão geral

Ferramenta de trabalho de escritório, não site de venda. Fundo claro e quase neutro, uma cor de ação (azul),
e cor de situação só onde há dado: verde concluído, vermelho erro, âmbar "precisa de você", cinza fila.
Nada de capa, foto, degradê, brilho, vidro fosco ou "três cartões arredondados".

## Cores

| Papel | Valor | Uso |
|---|---|---|
| Fundo da página | `#F6F6F3` | `body` e `theme-color` |
| Cartão | `#FFFFFF` / `#FAFAF8` | tabela, detalhes, janelas / cabeçalho da tabela, registro |
| Texto | `#18181B` | todo texto principal |
| Texto suave | `#5B5B57` | dicas, subtítulos (6:1 no fundo) |
| Linhas | `#E4E4DF` / `#EEEEEA` | bordas de cartão / divisórias de linha |
| Borda de controle | `#8A8A85` | botão secundário, campo, opções |
| Ação | `#2547D0` (hover `#1C39AE`, fundo `#EEF5FE`) | botão principal, foco, linha selecionada |
| Perigo | `#B42318` sobre `#FDEAE7` | erro, Parar lote |
| Alerta | `#8A4600` sobre `#FFF0D4`, borda `#E09A12` | ação manual |

Situações (ponto / texto / fundo): concluído `#13946E` `#0B6A4F` `#E0F2EA`; andamento `#2547D0` `#1E3FB0` `#E4EFFC`;
manual `#E09A12` `#8A4600` `#FFF0D4`; erro `#D92D20` `#B42318` `#FDEAE7`; fila `#A1A19C` `#52524E` `#EEEEEA`.
Nunca violeta ou lilás (matiz OKLCH entre 270 e 330).

## Tipografia

- **Geist** (400/500/600/700) para tudo; **Geist Mono** para CPF, contagens, porcentagem, caminhos e registro.
- Corpo 14/20. Título da página 28/34, peso 700, `-0.015em`. Títulos de janela 18 a 20, peso 700.
- Rótulos pequenos: 12/16, peso 600, maiúsculas, `0.04em`.
- Números alinhados (`tabular-nums`) na página toda; títulos com `text-wrap: balance`.

## Espaço e formas

- Margem lateral de 28px (16px abaixo de 640px), igual dos dois lados. Espaços entre blocos: 8, 12, 16, 20.
- Cantos: `--r-sm` 8px (botões, campos, caixas internas), `--r-md` 12px (painéis, avisos), `--r-lg` 20px (janelas).
  Formato de pílula (999px) só nas etiquetas de situação e nos pontos.
- Sem sombra nos cartões: borda de 1px faz o trabalho.

## Componentes

- **Botões:** 44px de altura. Um botão azul cheio por tela, na ação principal (Iniciar lote, Adicionar N servidores).
  Secundário: branco com borda. Perigo: contorno vermelho, cheio só para confirmar. Âmbar cheio só para "Já cliquei".
  Botão só com ícone: 44x44, sem borda, com `aria-label`.
- **Filtros e opções:** botões alternáveis de 44px com o mesmo canto dos outros botões; marcado = fundo escuro ou azul.
- **Tabela:** grade com `role="table"`; nome é o link da linha (sublinhado que se desenha); progresso em barra fina.
- **Janelas:** véu escuro a 40%, foco preso dentro, Esc fecha, foco volta para quem abriu.
- **Campos:** 44px, rótulo visível acima, foco = borda azul + halo de 3px.

## Movimento

- Tempos: 150ms entrando, 120ms saindo, 90ms ao clicar; curva `cubic-bezier(.2,.8,.2,1)`.
- Botão sobe 1px no hover (só mouse) e afunda 1px ao clicar; janelas entram com esmaecer e 6px de queda (200ms).
- Animar só `transform` e `opacity` (a barra de progresso usa `scaleX`, nunca `width`).
- Com "reduzir animações" ligado, só as cores mudam. Nada se mexe por causa da rolagem.

## Textos

- Português simples, segunda pessoa. Botão = verbo + objeto ("Abrir pasta", "Parar lote").
- Carregando termina com "…". Erro diz o que fazer ("Confira se o python web.py ainda está rodando").
- Senha nunca aparece; CPF sempre mascarado (`•••.222.333-••`).

## Não fazer

- Página de venda (capa, seções de tela cheia, fotos), degradê, sombra pesada, terceira fonte.
- Cor nova fora da tabela acima; azul em outra coisa que não seja ação ou andamento.
- Controle menor que 44px, foco invisível, texto que some com movimento reduzido.
