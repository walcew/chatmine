# chatmine

CLI que extrai o histórico de chats de apps desktop **reaproveitando a sessão local
já autenticada** — sem abrir fluxo OAuth nem depender de consentimento corporativo de
app. A saída é um schema canônico (`messages.jsonl` + `conversations.json` + um
`summary.md`) pensado para ser consumido por ferramentas de IA, sem precisar de um
conector MCP.

> **Só os seus próprios dados.** O `chatmine` lê apenas o que a sua conta, na sua
> máquina, já tem acesso, reutilizando a sessão que o app já abriu para você. Não
> contorna autenticação, não acessa dados de terceiros e não deve ser usado para isso.

## Como funciona

1. Descobre a chave mestra de criptografia de cookies do SO (Keychain no macOS, DPAPI
   no Windows).
2. Lê e decripta os cookies de sessão do cofre Chromium embutido no app.
3. Chama a API nativa do app com a sessão viva, lista as conversas e pagina as mensagens.
4. Normaliza tudo para o schema canônico e grava em `--out`.

A camada de decriptação é genérica (um `ChromiumVault` por app); cada app é um
**provider**. Hoje: `teams` (via API) e `whatsapp` (100% local: lê o `ChatStorage.sqlite`
do app no macOS, o IndexedDB do WhatsApp Web no Windows). Cada provider tem um ramo por
sistema operacional (`sys.platform`) quando a fonte muda entre macOS e Windows; a CLI, o
registry e o schema de saída são os mesmos nos dois. Adicionar Slack/Discord é declarar o
cofre deles + o cliente de API + a normalização — nenhuma cripta nova.

## Instalação

```bash
brew install walcew/tap/chatmine
chatmine skill install    # opcional: ensina a CLI aos agentes de IA desta máquina
```

A partir do código-fonte (macOS ou Linux):

```bash
pipx install .
# ou, para desenvolvimento:
python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
```

No **Windows** não há `brew`; instale por `pipx` ou `pip` a partir do código-fonte
(Python 3.11+):

```powershell
py -m pip install --user pipx    # uma vez, se ainda não tiver o pipx
py -m pipx install .
# ou, para desenvolvimento:
py -m venv .venv; .venv\Scripts\activate; pip install -e ".[dev]"
```

O provider `whatsapp` no Windows depende de `ccl_chromium_reader` (instalado junto, a
partir do GitHub), então a instalação no Windows precisa de acesso à rede ao `git`.

## Uso

```bash
chatmine providers                         # lista os providers registrados
chatmine teams accounts                    # contas (tenants) com sessão local válida
chatmine teams accounts --profile tfl      # perfil pessoal (default: tfw = work)
chatmine teams extract --account contoso.com --days 7 --out ./out
chatmine teams extract --days 7 --raw      # inclui o JSON cru de cada mensagem
chatmine whatsapp extract --days 7 --out ./out
chatmine whatsapp extract --profile business --days 7   # WhatsApp Business
chatmine teams extract --since 2026-10-01 --until 2026-10-02   # janela fixa (fuso local; --until só data vai até 23:59:59)
chatmine search "cotação" --days 3                # busca em todos os providers; JSON no stdout
chatmine search "cotação" --days 3 --provider teams --from ana --context 1
chatmine search "" --from ana --days 2            # query vazia + --from: últimas mensagens de alguém
```

`--account` aceita tenant-id (ou prefixo), UPN ou domínio. Sem ele, usa a conta com a
credencial emitida mais recentemente.

### Pré-requisitos (Teams)

New Teams (`com.microsoft.teams2` no macOS / MSIX `MSTeams_*` no Windows) instalado e
logado em ≥ 1 conta work/school, aberto recentemente (a sessão vive ~24h; reabra o app
para renovar). Python 3.11+.

No Windows, rode sob o **mesmo usuário** logado no Teams. **Pode deixar o Teams aberto**:
o arquivo de cookies de sessão fica travado pelo app, e o chatmine lê uma cópia dele a
partir do próprio processo que o mantém aberto, sem privilégio de administrador. Perfis
com app-bound encryption (v20) exigem privilégios SYSTEM — o CLI detecta e explica.

### Pré-requisitos (WhatsApp)

**macOS** — WhatsApp Desktop nativo (`/Applications/WhatsApp.app`) instalado e sincronizado.
O provider lê, em modo read-only, o `ChatStorage.sqlite` do group container
(`~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared`) e resolve nomes pela
agenda sincronizada (`ContactsV2.sqlite`). Não há API, token nem expiração de sessão.
Mensagens próprias saem com `from.mri = "self"`. Edição, reações e reply não são
extraídos (ficam em protobuf). Anexos apontam para o arquivo local, quando baixado.

No **Windows** o WhatsApp Desktop é um wrapper WebView2 do WhatsApp Web, e o histórico
fica no IndexedDB do Chromium. O provider lê essa base via `ccl_chromium_reader`, sem
rede: chats, remetente, timestamps, tipo, reações, citações e — enquanto o WhatsApp
Desktop está **aberto** — o texto das mensagens (e a legenda de mídia). O texto fica
cifrado em `msgRowOpaqueData` (AES-128-CBC) e a chave sai de um HKDF com a chave-mestra
do `wawc_db_enc`, o `WebEncKeySalt` do localStorage e o `companion_enc_static`, que o
servidor manda no login e o app só guarda em memória — o provider lê esse valor da
memória do renderer WebView2 (read-only) e só aceita o candidato que decifra mensagens
do próprio perfil. Com o app fechado, a saída volta a ter só a metadata
(`contentText == ""`). Mensagens próprias saem com `from.mri = "self"`; os anexos
trazem nome e tipo, mas sem caminho local.

A primeira leitura do WhatsApp no Windows desserializa a base inteira (1–2 min); as
mensagens já lidas ficam em cache em `%LOCALAPPDATA%\chatmine\whatsapp` (o registro cru,
cifrado, não o texto), com chave por linha + `seq`, então as leituras seguintes levam
~30 s e só reprocessam o que mudou. O WhatsApp pode ficar aberto durante a extração.

## Skill para agentes de IA

A CLI traz embutida uma skill (em inglês) que ensina agentes de IA a usá-la:

```bash
chatmine skill            # imprime a skill
chatmine skill install    # instala para os agentes desta máquina
```

O `install` segue a lógica do `npx skills add -g`. A cópia canônica vai para
`~/.agents/skills/chatmine`, que já é lida por Codex, Cursor, Gemini CLI, GitHub Copilot,
OpenCode e outros. Claude Code, Windsurf, Goose e Kiro, quando instalados, ganham um
link para ela. Rode de novo depois de atualizar o chatmine.

## Teste manual (smoke test)

O caminho de extração ao vivo exige uma sessão autenticada real, então não roda em CI.
Para validar ponta a ponta:

```bash
chatmine teams accounts        # deve listar ao menos uma conta
chatmine teams extract --days 1 --out /tmp/chatmine-smoke
cat /tmp/chatmine-smoke/summary.md
```

No Windows, com o WhatsApp Desktop aberto, `chatmine whatsapp extract --days 1 --out
%TEMP%\chatmine-smoke` deve trazer `contentText` preenchido (sem o app aberto, só
metadata).

Os testes automatizados (`pytest`) cobrem só as partes determinísticas: normalização,
montagem de query e o registry.

## Licença

MIT.
