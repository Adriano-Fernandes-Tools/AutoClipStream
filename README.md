<p align="center">
  <img src="scripts/assets/logo_128.png" alt="AutoClipStream Logo" width="96" />
</p>

<h1 align="center">AutoClipStream</h1>

<p align="center">
  Captura Continua de Lives, Transcricao Whisper, Analise com IA, Cortes Automaticos e Marcadores para Adobe Premiere Pro
</p>

---

Sistema Windows para capturar transmissoes ao vivo da Twitch e do YouTube, segmentar continuamente em blocos MKV, transcrever audio com faster-whisper (GPU ou CPU), detectar destaques com energia de audio + texto + chat ao vivo + IA local ou externa, gerar sequencias XML para Adobe Premiere Pro e extrair clipes MP4 com legendas SRT sincronizadas.

---

## Instalacao para Usuarios (Sem Python Instalado)

1. Baixe `AutoClipStream-Setup.exe` na pagina de [Releases](https://github.com/Adriano-Fernandes-Tools/AutoClipStream/releases).
2. Execute o instalador, escolha o diretorio desejado e selecione se deseja criar atalho na Area de Trabalho ou iniciar junto com o Windows.
3. Ao abrir pela primeira vez, o **Assistente de Primeiro Uso** verifica automaticamente o ambiente, permite instalar o FFmpeg com um clique (caso nao exista no computador), configurar pastas, ajustar o Whisper e cadastrar seu primeiro canal.
4. Quando a janela for minimizada ou fechada mantendo o servidor ativo, o aplicativo permanece disponivel na **bandeja do sistema (System Tray)** perto do relogio do Windows.

### Atualizacoes Automaticas

O AutoClipStream consulta o GitHub Releases automaticamente (ou manualmente pelo icone da bandeja e em **Configuracoes Globais**) e permite baixar e aplicar novas versoes sem apagar seus canais ou gravacoes.

---

## Estrutura do Repositorio

```text
AutoClipStream/
|-- scripts/
|   |-- assets/                # Icones e logotipos da aplicacao
|   |-- plugins/               # Detectores modulares (OCR, Gemma Vision)
|   |-- config.py              # Resolucao de caminhos (dev/instalado) e configuracoes
|   |-- version.py             # Versao unica da aplicacao
|   |-- env_manager.py         # Diagnostico e download automatico do FFmpeg
|   |-- update_manager.py      # Auto-atualizacao via GitHub Releases
|   |-- tray_manager.py        # Icone nativo na bandeja do Windows (Win32 ctypes)
|   |-- hardware_profile.py    # Deteccao automatica de CPU, RAM e GPU
|   |-- llama_manager.py       # Runtime integrado llama.cpp + GGUF
|   |-- chat_capture.py        # Captura Twitch IRC e analise de picos/idioma
|   |-- stream_app.py          # Servidor HTTP, dispatcher --worker/--module e API
|   |-- gravar_lives.py        # Gravador continuo multi-canal (Streamlink / yt-dlp)
|   |-- auto_clip.py           # Engine multimodal de scoring e estado vivo
|   |-- preparar_lote.py       # Whisper + extracao de frames de contexto
|   |-- finalizar_lote.py      # Organizacao de lotes e XML Premiere
|   |-- cortar_marcadores.py   # Recorte MP4 e geracao de legendas SRT
|   |-- editar_vertical.py     # Renderizador vertical 9:16
|   |-- premiere_xml.py        # Gerador xmeml v4
|   `-- app_ui.html            # Interface web e assistente inicial
|-- installer/
|   `-- AutoClipStream.iss     # Script Inno Setup do instalador Windows
|-- AutoClipStream.spec        # Especificacao PyInstaller (--onedir)
|-- build_installer.ps1        # Pipeline local de build e smoke tests
|-- .github/workflows/
|   `-- release.yml            # CI/CD Windows release no GitHub Actions
|-- requirements.txt           # Dependencias Python para execucao em fonte/build
|-- canais.example.json        # Configuracao modelo de canais
|-- CHANGELOG.md               # Historico de versoes
`-- Abrir Stream-clipping App.bat
```

---

## Execucao a partir do Codigo-Fonte (Desenvolvimento)

Requer Python 3.10+ (testado em Python 3.12 e 3.14):

```bat
pip install -r requirements.txt
py scripts\stream_app.py --open-app
```

Ou execute `Abrir Stream-clipping App.bat`. Acesse no navegador em `http://127.0.0.1:8795`.

---

## Gerar Executavel e Instalador Windows Localmente

Requer Python + dependencias de `requirements.txt` e Inno Setup 6 (`winget install JRSoftware.InnoSetup`):

```bat
build_installer.bat
```

Saidas geradas em `dist\AutoClipStream\` (aplicacao empacotada) e `dist\AutoClipStream-Setup.exe` (instalador).

---

## Armazenamento de Dados

- **Modo desenvolvimento (codigo-fonte):** salva configuracao (`canais.json`), gravacoes (`canais/`), binarios (`bin/`) e modelos (`models/`) na raiz do repositorio.
- **Modo instalado (Windows Setup):** salva dados do usuario em `%LOCALAPPDATA%\AutoClipStream` para preservar canais, modelos e gravacoes durante atualizacoes ou desinstalacao (ou na propria pasta caso exista o arquivo `portable.marker`).
