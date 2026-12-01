# Changelog

## Versao 1.2.0
### Nova interface
- Sidebar enxuta: logo, versao, servidor compacto, **Gravar todos** (grava so canais ativos) e lista de canais com foto de perfil e status (gravando, ao vivo, offline, inativo, processando). Canais inativos aparecem em cinza.
- Card de "Atualizacao disponivel" no rodape da sidebar.
- Gaveta de configuracao do canal (engrenagem no topo) com "Canal ativo", modos de automacao, IA e limpeza da fila.
- Topo do canal com foto, status e acoes: Gravar/Parar, Transcrever, Gerar cortes, **Preparar p/ Edicao** (antigo "Lote Premiere") e Cancelar tarefa.
- Pipeline de 5 etapas (Gravacao, Transcricao, Analise IA, Edicao, Cortes) com contagem, progresso e modo Auto/Manual por etapa.
- Lotes em cards; lotes prontos p/ edicao com grupo **Exportar** (Premiere, DaVinci, CapCut) indicando o que ja foi gerado.
- Clipes & Analytics: biblioteca agrupando versoes 16:9 e 9:16 com miniatura, player maior, KPIs (audio, fala, chat, visual, IA), momentos com rotulos legiveis ("Pico de audio" em vez de `audio_peak`), filtros e agrupamento de repetidos.
- Log ao vivo com filtros por origem e nivel, busca, pausar e copiar; ocupa o espaco restante da janela sem rolagem extra em telas FHD.

### Novidades
- Status de live em tempo real: a sidebar mostra quando o canal esta **ao vivo** (bolinha verde e jogo atual), offline ou gravando.
- Foto de perfil do canal (Twitch/YouTube/Kick) com cache local.
- "Cancelar tarefa" agora tambem interrompe a geracao de cortes.

### Correcoes
- Whisper carrega o modelo do cache local sem consultar o Hugging Face a cada uso (evitava travas de varios minutos e o aviso de `HF_TOKEN`).
- FFmpeg: o app passa a baixar a build estavel em vez da master, que exigia driver NVIDIA muito recente e jogava os cortes para a CPU. Apos instalar, testa o NVENC e troca automaticamente uma build master ja instalada.
- Falha do NVENC e registrada uma unica vez, em vez de repetir a cada clipe.

## Versao 1.1.5
- Aumentada a altura do console de logs (`height: calc(100vh - 340px)`) para acompanhar a parte inferior da janela sem deixar espaço vazio.
- Inicializacao automatica da IA Local (`llama.cpp`) antes de rodar analises que precisam de IA caso ela esteja selecionada mas ainda nao carregada.

## Versao 1.1.4
- Corrigida a pré-transcrição automática sob demanda em `Gerar Cortes` (`_run_pre_transcribe_sync` passava uma lista aninhada para `build_script_command`, causando `expected str, bytes or os.PathLike object, not list`).
- Corrigida a exclusão de clipes 9:16 (e demais MP4s) em `Clipes & Analytics`: o player HTML5 é descarregado antes da exclusão no Windows e erros de permissão agora são reportados corretamente.
- Dashboard de `Clipes & Analytics`: pontos do gráfico e linhas de momentos que geraram clipes agora aparecem destacados em laranja (`Clipe gerado`).
- Legenda pop do Estúdio Vertical 9:16 agora usa cor de destaque diferente (`ciano`/`rosa`) quando detecta idioma diferente do idioma principal da live.
- Análise de chat (`chat_capture.py`) agora segue o idioma detectado na transcrição do vídeo quando disponível.

## Versao 1.1.3
- Corrigido bug na interface em que os seletores de "Potencia do Whisper" e "Dispositivo Whisper" em Configuracoes Globais voltavam para "Automatico" apos ~2 segundos durante o polling de status.
- Melhorada a deteccao e fallback CUDA do Whisper: registra DLLs CUDA locais (`bin/llama/`), reduz o limiar minimo de VRAM livre para `1200 MB` usando `int8_float16` quando a GPU compartilha memoria com o `llama.cpp`, e registra no log o motivo exato caso caia para CPU.
- Log de analise do Auto-Clip agora indica explicitamente quando a IA (`llamacpp`/`api`/`local`) participa da pontuacao e detalha os scores por fonte (audio, texto, IA).

## Versao 1.1.2
- Fixada compatibilidade entre `faster-whisper` e `PyAV` (`av>=11.0.0,<19.0.0` em `requirements.txt` + guard em runtime `_ensure_pyav_open_compat`), corrigindo o `TypeError: open() got an unexpected keyword argument 'metadata_errors'` causado pelo PyAV 19 em builds limpos.
- Workers empacotados (`--worker`) agora capturam excecoes e registram o traceback no log de forma limpa, evitando o dialogo modal bloqueante do PyInstaller no Windows.
- Adicionado teste rapido de decodificacao `faster-whisper` + `PyAV` no script de build (`build_installer.ps1`).

## Versao 1.1.1
- Auto-transcricao Whisper sob demanda ao clicar em "Gerar Cortes" quando o bloco ainda nao foi transcrito e o Whisper nao estiver desativado, mantendo logs honestos sobre `.srt`.
- Loader resiliente para Whisper (`load_whisper_model_resilient`) com retry contra bloqueio momentaneo de arquivo (`model.bin`) no Windows apos download e `HF_HUB_DISABLE_XET`.
- Remocao de sufixos internos entre parenteses (`02_para_processar`, `03_em_processamento`, `04_para_edicao`, `estado_live.md`) na interface web.
- Correcao critica: `HF_HUB_CACHE` agora aponta para `huggingface/hub/` em vez de `huggingface/`, resolvendo o `RuntimeError: Unable to open file 'model.bin'` no editor vertical 9:16 causado por symlinks relativos do HuggingFace que nao conseguiam resolver o blob real.

## Versao 1.1.0
- Plugins multimodais integrados: deteccao de mudancas de cena via FFmpeg (`scene_detector.py`), OCR nativo do Windows com filtros especificos por jogo (GTA, Fortnite, FPS, LoL) e suporte ao `llama.cpp` no plugin de visao, sempre com timestamps reais.
- Nova aba "Clipes & Analytics" na interface web com Mini Player HTML5 (streaming HTTP 206 + toggle de legenda WebVTT) e Dashboard interativo de picos de emocao (Audio, Transcricao, Chat IRC e Visao/Cenas).
- Estudio Vertical 9:16 integrado na UI (`editar_vertical.py`): calibracao visual interativa da Webcam e Gameplay sobre quadro real da live, fallback de fontes e presets universais para qualquer canal novo.
- Novos exportadores de timeline em `04_para_edicao/`: DaVinci Resolve (CMX 3600 `.edl` com marcadores `* LOC:`) e CapCut Desktop (`draft_content.json` + `draft_meta_info.json`).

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
