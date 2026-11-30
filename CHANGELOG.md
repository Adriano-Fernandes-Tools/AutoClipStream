# Changelog

## Versao 1.0.2
- Controle rigoroso de instancia unica via Mutex do Windows: abrir o app pelo Iniciar ou pela bandeja foca a janela existente em vez de abrir outra instancia.
- Fluxo de auto-atualizacao corrigido: fecha a janela antiga, aguarda o encerramento do processo antes de instalar e oculta janelas de prompt durante o reinicio.
- Abertura de pastas no Windows Explorer agora traz a janela para o primeiro plano.

## Versao 1.0.1
- Fallback automatico via paginas publicas do GitHub em `llama_manager.py` e `update_manager.py` para evitar bloqueio `HTTP 403` (rate limit) da API REST.
- Correcao do carregamento de plugins em builds empacotados e execucao silenciosa do OCR do Windows sem janela de console.
- Fallback Win32 garantido no seletor de pastas caso o `tkinter` falhe.

## Versao 1.0.0
- Empacotamento standalone para Windows sem dependencia previa de Python ou FFmpeg.
- Instalador Windows (Inno Setup) com escolha de diretorio, atalho na Area de Trabalho e inicializacao opcional com o sistema.
- Icone nativo na bandeja do sistema (Win32) para abrir o painel, pasta de gravacoes, verificar atualizacoes e encerrar com seguranca.
- Assistente de primeiro uso na interface web com diagnostico automatico e download em um clique de FFmpeg e IA local (llama.cpp).
- Sistema de auto-atualizacao integrado via GitHub Releases.
- Ajustes de VAD e alinhamento word-level do Whisper para evitar legendas antecipadas no silencio.
