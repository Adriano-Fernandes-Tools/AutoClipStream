# Changelog

## Versao 1.4.0
### Aba Publicar (em breve)
- Nova aba "Publicar" com a etiqueta "em breve": mostra a tela de publicacao borrada (com os seus clipes ao fundo), sem clique, e o aviso do que vem por cima (postar os clipes 9:16 no YouTube Shorts, TikTok e Instagram Reels).
- Por tras, a publicacao ja esta pronta e desligada por uma chave (`PUBLICAR_ATIVO` no `publisher.py`; cada rede tambem tem a sua em `REDES_ATIVAS`). Enquanto desligada, a fila nao roda, as rotas `/api/publish/*` recusam e o botao "Publicar" do player nao aparece.
- O que fica pronto para quando ligar:
  - escolher clipes da biblioteca e usar o 9:16 pronto ou gerar com o preset vertical do canal;
  - titulo, descricao e hashtags sugeridos pela IA (ou texto automatico sem IA), editaveis;
  - fila com status, "Tentar de novo", remover e "Copiar texto"; video e `.txt` do post em `canais/<canal>/para_postar/<data>/`;
  - envio para o YouTube Shorts com a conta de quem usa o programa (login do Google, varias contas, privacidade por canal, envio retomavel se a internet cair, pausa de 30 min no limite diario, permissao criptografada pelo Windows);
  - envio para TikTok e Instagram Reels escrito, mas dependente da aprovacao dos apps em cada plataforma.

## Versao 1.3.4
### Chat da Twitch e foto do canal
- O chat da Twitch agora conecta pela porta 443 (a mesma do HTTPS) e so usa a 6697 como reserva. Em muitas redes, provedores e antivirus as portas de chat (6697/6667) sao bloqueadas e o chat ficava "indisponivel (WinError 10054)" a live inteira.
- Foto do canal: com o canal offline a Twitch as vezes devolve uma pagina generica cuja imagem e o logo da Twitch, e o app guardava esse logo como foto por 7 dias. Agora o logo e ignorado, o app tenta de novo algumas vezes e, se nao conseguir, tenta de novo em 20 min (enquanto isso aparece a inicial do canal). Fotos antigas que eram o logo sao descartadas sozinhas.

## Versao 1.3.3
### Clipes saem mais rapido
- A codificacao dos clipes na GPU (NVENC) usa um modo mais rapido: 5 clipes de 30 s de um bloco 1080p60 em ~21 s em vez de ~31 s, com a mesma qualidade visual (arquivos ~20% maiores).
- Com NVENC, os clipes de um bloco saem 2 de cada vez (placas com mais de um codificador NVENC ganham ainda mais; com um so, nao fica mais lento). Na CPU (libx264) continuam 1 por vez.
- A extracao de clipes roda com prioridade baixa, sem disputar CPU com a gravacao.
- Cancelar "Gerar cortes" no meio da extracao nao mostra mais "Erro ao cortar clip".

## Versao 1.3.2
### Biblioteca de cortes mais leve
- Selecionar um clipe troca so o player: a lista nao e recriada, as miniaturas nao recarregam e a rolagem fica onde estava.
- As atualizacoes automaticas da tela (gravacao ao vivo, tarefas) nao recriam mais a biblioteca nem o player.
- Miniaturas viraram imagens JPG pequenas geradas uma vez e guardadas em cache (`_sistema/cache/clip_thumbs`), carregadas so quando aparecem na tela. Antes cada item abria o proprio video (ate 80 ao mesmo tempo).
- "Limpar fila pos-clip" renomeado para "Excluir gravacao apos os clipes" tambem na faixa do canal e nas configuracoes.

### Whisper e IA local descarregam quando nao estao em uso
- O Whisper agora fica carregado entre um bloco e outro (antes cada transcricao abria um processo novo e recarregava o modelo).
- Whisper e IA local (llama.cpp) sao descarregados da memoria (RAM/VRAM) depois de um tempo sem uso: 10 min por padrao, ajustavel em Inteligencia artificial > "Descarregar Whisper e IA sem uso" (5, 10, 30 min, 1 hora ou nunca). Eles sobem sozinhos no proximo uso e nunca sao descarregados no meio de uma transcricao ou resposta.
- Enquanto algum canal grava com transcricao, cortes ou timeline em automatico, os modelos que ele usa ficam carregados (o proximo bloco vai precisar deles); a contagem so comeca quando a gravacao para.
- Com processamento automatico, Whisper e IA local comecam a carregar ~1 min antes do bloco fechar, entao o primeiro bloco da live nao espera mais ~15-20 s pelo carregamento.
- O bloco que acabou de fechar comeca a ser transcrito/cortado na hora (antes esperava ~18 s: 15 s de folga mais o intervalo da verificacao).

### App mais leve
- A atualizacao da tela (a cada 2 s) ficou cerca de 3x mais rapida: as pastas do canal nao sao mais recriadas a cada consulta, o `canais.json` so e relido quando muda e as pastas de cortes sao lidas uma vez por canal, em vez de varias vezes por gravacao.
- Abrir o app nao espera mais medir a duracao de todas as gravacoes (era ~4 s com 25 gravacoes); as duracoes aparecem em seguida.
- Analise de audio dos cortes ~8x mais rapida (87 s -> 11 s num bloco de 10 min): o ffmpeg nao decodifica mais o video so para medir o som, volume geral e picos saem de uma unica leitura e a medicao de volume usa `ebur128` (mesmo valor em LUFS, sem reamostrar a 192 kHz).
- Deteccao de cenas (a etapa mais pesada da analise, ~40 s por bloco) nao fica mais na fila: com o Whisper na GPU ela comeca enquanto ele transcreve, senao roda junto com o audio e a IA. O resultado fica salvo em `_sistema/cache/cenas` (Gerar cortes de novo nao recalcula). Analise de um bloco de 10 min: ~54 s -> ~43 s, ou ~12 s quando as cenas ja ficaram prontas durante o Whisper. Ela tambem roda com prioridade baixa (nao disputa CPU com a gravacao) e o tempo limite acompanha o tamanho do bloco (em PCs mais fracos desistia em 2 min e o bloco ficava sem cenas).
- Whisper na GPU transcreve varios trechos de fala de uma vez (modo em lote do faster-whisper): bloco real de 10 min em 21 s em vez de 34 s, com o mesmo texto e os mesmos tempos das falas. Na CPU continua no modo normal; se faltar memoria de video, volta sozinho para o modo normal.
- Timeline IA de blocos ainda sem transcricao usa o Whisper que ja esta carregado, em vez de abrir outro. Blocos sem fala (transcricao vazia) nao sao mais transcritos de novo na timeline.
- Com a janela minimizada ou escondida, a tela atualiza a cada 30 s em vez de 2 s (volta ao normal na hora ao reabrir).
- A cada atualizacao a tela recebe so as linhas novas do log, em vez de repetir ate 150 linhas por canal (~26 KB -> ~9 KB por consulta).
- O Whisper vai direto ao modo que a GPU suporta (ex.: `int8` em placas sem float16), sem as tentativas e avisos a cada transcricao.

## Versao 1.3.1
### Cortes sempre com transcricao
- Clipes sempre usam a transcricao: em Auto ou Manual, o app transcreve o bloco antes de analisar (inclusive com o corte automatico ligado e a transcricao em Manual, e no botao Clipar). So pula o Whisper com a transcricao Desativada. Se o Whisper falhar, o bloco nao e clipado sem transcricao e o app tenta de novo em 10 min.
- Momentos sugeridos pela IA sao alinhados a fala citada na transcricao (a IA acertava a frase mas errava o segundo, e o clipe saia sem a fala e sem legenda).
- Clipes de picos de audio longe de qualquer fala nao recebem mais o nome de uma frase distante.

### Automacao
- Painel Automacao alinhado aos cards de etapa: sai "Preparar p/ Edicao" (a Timeline IA ja prepara e gera o XML juntos), ordem Transcricao, Cortes, Timeline IA e textos atualizados. "Limpar fila pos-clip" virou "Excluir gravacao apos os clipes".
- Com Timeline IA e Cortes em Auto, a gravacao so vai para a timeline depois de cortada (antes podia ser movida no meio da transcricao/corte), e so os blocos prontos sao movidos.

### Correcoes
- Excluir uma gravacao em uso pelo corte automatico dizia "excluida", mas so apagava a transcricao e deixava o video. Agora o app avisa que ela esta em uso.
- Corte automatico entrava em loop reanalisando (e recortando) blocos em que o Whisper nao achou fala.
- Erro "Expecting value" nos watchers ao salvar configuracoes: o `canais.json` agora e gravado de forma atomica.

## Versao 1.3.0
### Gravacoes no lugar do pipeline de lotes
- A aba **Gravacoes & Timelines** lista cada bloco gravado com miniatura, duracao e situacao (transcrito, clipes, pontos marcados), e os botoes **Transcrever**, **Gerar cortes** e **XML** ao lado de cada um.
- **XML** num clique: a IA escolhe os melhores trechos, monta a timeline e a gravacao desce para **Prontos p/ edicao**, com Premiere, DaVinci, CapCut e legenda. Nao e mais preciso "Preparar p/ Edicao" antes.
- Selecao multipla: marque varias gravacoes para transcrever, gerar cortes ou **Juntar e gerar XML** numa timeline so.
- Menu **...** em cada gravacao (assistir, abrir pasta, ver/editar a transcricao, refazer transcricao ou cortes, mover para descartados, excluir) e em cada timeline (resumo da IA, legenda, refazer com a IA, voltar para gravacoes, excluir). O menu abre para cima quando nao cabe embaixo.
- Cards de etapa no topo agora sao 4 (Gravacao, Transcricao, Cortes, Timeline IA), com contagem, barra de progresso e Auto/Manual. "Analise IA" e "Edicao" viraram uma etapa so.
- A IA reaproveita a analise ja feita pelo "Gerar cortes" do bloco e usa a IA e o jogo configurados no canal.
- "Cancelar tarefa" tambem interrompe a geracao da timeline; o lote fica aguardando e pode ser retomado com **Gerar XML**.

### Pastas dos canais reorganizadas
- Cada canal agora tem so as pastas que aparecem na tela: `gravando/`, `gravacoes/`, `prontos_para_edicao/`, `cortes/` e `descartados/`. O que e interno (lotes em preparo, historico, cache, transcricoes do Whisper e arquivos de estado) fica em `_sistema/`, pasta oculta.
- A legenda `.srt` e o chat ficam ao lado do video em `gravacoes/` e acompanham o bloco quando ele vira timeline (ou volta para as gravacoes).
- Timelines novas ganham nome legivel com a data e a hora do primeiro bloco (ex.: `2026-12-01_14h05`) em vez de `lote_20261202_152744`.
- Na primeira abertura, o app migra automaticamente as pastas antigas (`01_gravando` ... `06_arquivo_descartados`, `_historico_lotes`, `_cache_frames`, `_pre_transcricoes`), sem sobrescrever nada, e corrige os caminhos dos XML/EDL/CapCut ja gerados.

### Gravador
- Canal offline nao enche mais o log: em vez dos erros do streamlink/yt-dlp/FFmpeg a cada tentativa, aparece uma unica mensagem "Canal offline. Aguardando a live comecar" e um aviso "Live no ar!" quando a gravacao comeca.
- O chat da Twitch so conecta enquanto ha gravacao e, se falhar, tenta de novo com intervalo crescente e sem repetir a mensagem a cada 10 s.

### Legenda da timeline
- Cada timeline pronta ganha uma legenda unica (`<canal>_<lote>_legenda.srt`) juntando as falas de todos os blocos, ja sincronizada com o XML. No Premiere ou no DaVinci, importe o arquivo e solte no inicio da timeline. Botao **CC** no grupo Exportar.

### Clipes
- Botao **Clipar** em "Momentos detectados" para gerar o clipe de um momento especifico (some quando o momento ja virou clipe).
- "Cancelar tarefa" interrompe de fato a geracao de cortes: encerra na hora o FFmpeg, a analise e o Whisper, e registra o cancelamento no log.
- Nomes de pastas internas (`02_para_processar` etc.) trocados por descricoes legiveis na interface.

### Organizacao das pastas de cortes
- Cada bloco tem uma unica pasta em `cortes/<bloco>/` (sem os prefixos `cortes_`/`auto_`), com os clipes manuais, automaticos e do botao Clipar.
- A analise do bloco (momentos e scores do Clipes & Analytics) passa a ficar dentro dessa pasta (`analise.json`), em vez de `marcadores_automaticos/`. Apagar a pasta do corte apaga tambem a analise.
- Na primeira abertura, o app reorganiza automaticamente as pastas antigas (clipes com mesmo nome sao mantidos com prefixo de origem).
- Com pasta de saida personalizada, os clipes ficam em `<saida>/<canal>/<bloco>/`.

### Correcoes
- Foto de perfil de canais do YouTube nao carregava (pagina do canal passa de 2 MB).
- Momentos de clipes gerados no modo automatico (`auto_<bloco>`) agora aparecem como "clipados" no Analytics.
- Removido o botao "Cancelar tarefa" duplicado do topo do canal (fica o da faixa de tarefa em andamento).
- Marcadores feitos ao vivo passam a entrar na analise do lote (o campo do arquivo nao era reconhecido).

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
