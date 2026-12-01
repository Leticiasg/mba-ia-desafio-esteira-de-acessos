# Esteira de acessos da Nimbus

API que recebe pedidos de admissão e desligamento escritos pelo RH em português e cria ou revoga os acessos nos quatro sistemas da Nimbus (e-mail, GitHub, chat e nuvem). Um agente Gemini lê o texto; a conferência no diretório, a lista de acessos e as chamadas aos sistemas ficam em código.

Enunciado original: https://github.com/devfullcycle/mba-ia-desafio-esteira-de-acessos

O código da solução está no pacote `esteira/`. As pastas `dados/`, `nimbus/` e `testes/` são as do repositório base, sem alteração, e nada em `esteira/` importa `nimbus/`.

| Arquivo | O que faz |
|---|---|
| `esteira/api.py` | Rotas da API, execução do workflow e tradução das pausas do ADK em pendências |
| `esteira/workflow.py` | Grafo do workflow (Google ADK 2.15.1) e todos os nós |
| `esteira/agente.py` | O único agente: lê o texto e devolve o pedido estruturado |
| `esteira/diretorio.py` | Cliente MCP do diretório da empresa |
| `esteira/politica.py` | Lista de acessos e e-mail calculados a partir de `dados/politica.json` |
| `esteira/sistemas.py` | Clientes dos quatro sistemas, com repetição sem duplicar |
| `esteira/registro.py` | Tabelas de pedidos e trilha de auditoria no SQLite |

## Arquitetura

### O grafo

```mermaid
flowchart TD
    START([START]) --> preparar_entrada
    preparar_entrada --> interpretar["interpretar (LlmAgent)"]
    interpretar --> conferir
    conferir -- perguntar --> perguntar_rh
    perguntar_rh -- resposta do RH --> preparar_entrada
    conferir -- admissao --> aplicar_politica
    aplicar_politica --> email & github & chat & nuvem & aprovacao
    email & github & chat & nuvem & aprovacao --> juncao
    juncao --> concluir
    conferir -- desligamento --> revogar_email & revogar_github & revogar_chat & revogar_nuvem
    revogar_email & revogar_github & revogar_chat & revogar_nuvem --> juncao_desligamento
    juncao_desligamento --> concluir_desligamento
```

As arestas estão no fim de `esteira/workflow.py`, na construção do `Workflow`.

### Os nós

`preparar_entrada` junta o texto do pedido com as respostas que o RH já deu e busca no diretório (`listar_cargos`, pelo MCP) os ids de cargos e níveis. O agente recebe tudo num texto só, com as mensagens numeradas em ordem. Foi feito assim porque o agente roda sem histórico (`include_contents="none"`) e precisa ver a conversa inteira a cada volta, e porque a lista de ids do diretório deixa o modelo responder `engenheiro-de-software` e `pleno` em vez de "engenheira de software plena".

`interpretar` é o único agente (`esteira/agente.py`). É um `LlmAgent` com `output_schema` (`PedidoExtraido`: tipo, pessoa, time, cargo e nível, todos opcionais) e sem ferramentas. A instrução manda deixar `null` o que o texto não diz. Ele não consulta o diretório nem vê a política: a única tarefa dele é transcrever o texto num formato fixo, e uma saída errada é barrada no nó seguinte. O modelo é o `gemini-3.5-flash-lite`, um modelo pequeno e rápido: a tarefa é uma extração curta com formato fixo, e o que ele devolve é conferido em código logo depois. Quando o Gemini responde 429 ou 503, o próprio cliente do modelo repete a chamada (`retry_options`), até 5 tentativas com esperas de 5 a 30 s.

`conferir` é código. Confere no diretório, pelo MCP, o que o agente extraiu: o time com `consultar_time`, cargo e nível contra a lista de `listar_cargos` e, no desligamento, a pessoa com `consultar_colaborador` (precisa estar com situação `ativo`). O pedido gravado no state leva só o que foi conferido, com os ids do diretório, e `null` no resto; é ele que a API mostra enquanto espera o RH. Se falta dado ou o dado não existe no diretório, emite a rota `perguntar` com a mensagem para o RH. Se está tudo certo, grava também o gestor do time e emite a rota do tipo do pedido. Se o agente chamasse o MCP, a existência do time dependeria de o modelo lembrar de chamar a ferramenta; por isso a conferência ficou num nó de código.

`perguntar_rh` pausa o workflow com um `RequestInput`. A resposta do RH volta para `preparar_entrada`, e o agente lê o pedido de novo com a informação nova. Cada volta do laço usa um `interrupt_id` diferente (`rh-1`, `rh-2`...), porque o ADK identifica a pausa por esse id.

`aplicar_politica` é código: gera o e-mail e a lista de acessos com `esteira/politica.py`. Recebe time e nível já conferidos no diretório.

`email`, `github`, `chat` e `nuvem` são quatro ramos paralelos, um por sistema, criados por `ramo_do_sistema`. Cada um cria só os acessos não sensíveis do seu sistema, com `asyncio.gather` dentro do ramo. Um ramo que esgota as tentativas devolve a falha em vez de levantar erro. Assim a junção ainda recebe os cinco resultados, o pedido termina como `falhou` e `criados` lista o que os outros ramos criaram.

`aprovacao` é o quinto ramo, ao lado dos quatro sistemas. Sem sensíveis na lista, termina na hora. Com sensíveis, pausa com um `RequestInput` que leva o gestor do time e os sensíveis; quando o gestor responde, cria os sensíveis (se aprovado) ou termina sem eles (se recusado). Ele é um ramo paralelo porque, no ADK, uma pausa segura só o ramo onde ela acontece: os quatro sistemas criam os não sensíveis enquanto a decisão não chega. O nó usa `rerun_on_resume=True` para rodar de novo na retomada e ler a resposta em `ctx.resume_inputs`.

`juncao` (`JoinNode`) espera os cinco ramos, e `concluir` monta `acessos.criados` e a situação: `concluido`, ou `falhou` se algum ramo falhou.

`revogar_email`, `revogar_github`, `revogar_chat` e `revogar_nuvem` são os quatro ramos paralelos do desligamento, criados por `ramo_de_revogacao`. GitHub e chat não têm uma consulta "tudo desta pessoa", então esses ramos percorrem todos os times e canais que aparecem na política. `juncao_desligamento` e `concluir_desligamento` fazem o mesmo papel da admissão, com `acessos.revogados`.

### A API e a persistência

`esteira/api.py` roda o workflow com o `Runner` do ADK a cada chamada, até ele concluir ou pausar. O id do pedido é o id da sessão do ADK, e a sessão fica num `SqliteSessionService` em `var/esteira.db`. Quando o workflow pausa, a API guarda o `interrupt_id` e devolve uma pendência pública com id próprio. A resposta do RH ou do gestor volta ao workflow como um `FunctionResponse` de nome `adk_request_input` com esse `interrupt_id`, que é a forma de responder a uma pausa fora do `adk web`. Enquanto o pedido espera o gestor, `acessos.criados` mostra o que os quatro ramos de sistema já criaram: cada ramo grava a sua lista no state (`criados_email`, `criados_github` e assim por diante), e `concluir` monta a lista final.

No mesmo arquivo SQLite, `esteira/registro.py` mantém duas tabelas próprias: `pedidos` (situação, pendência, pedido estruturado e acessos) e `trilha`. Como tudo está em disco, a pendência e a trilha continuam lá depois de parar e subir a API de novo.

### Limitações do ADK e como foram contornadas

- O `RetryConfig` do ADK repete o nó inteiro e conta as tentativas por nó, sem guardar a contagem entre retomadas. Num ramo que cria vários acessos, repetir o nó refaria chamadas que já deram certo. A repetição ficou no cliente dos sistemas (`ClienteSistemas._repetir`), por chamada, e o `RetryConfig` não é usado.
- A saída de um agente não chega ao plugin como saída de nó, então uma trilha montada por plugin não veria o pedido extraído. A trilha é gravada pelos próprios nós (`registro.registrar_async`), inclusive o que o agente extraiu.
- A trilha gravada com `sqlite3` síncrono dentro dos nós travava o event loop enquanto o `aiosqlite` da sessão do ADK segurava o arquivo, e os pedidos terminavam com `database is locked`. Nos nós, a gravação roda numa thread (`asyncio.to_thread` em `registrar_async`).
- O `interrupt_id` muda a cada volta do laço com o RH, mas a pendência pública precisa manter o mesmo id enquanto o RH não manda um dado válido. Por isso a API separa os dois: o `pendencia_id` é dela, e o `interrupt_id` fica guardado na tabela `pedidos`.
- Com `output_schema`, o modelo às vezes omitia um campo em vez de mandar `null`, e a validação recusava a saída. Os cinco campos de `PedidoExtraido` têm `default=None`.

### O que não está tratado

Um pedido com nome de uma palavra só não tem como gerar o e-mail (primeiro nome e último sobrenome). Hoje `gerar_email` levanta erro e o pedido termina como `falhou`; a forma de tratar esse caso ainda não foi decidida.

Quando um ramo esgota as tentativas, os acessos que ele chegou a criar antes da falha não aparecem em `acessos.criados` (nem em `revogados`, no desligamento). Eles ficam na trilha, nas etapas `chamada_sistema`.

## Garantias

### 1. Quem decide acesso é a política

`esteira/politica.py`, função `calcular_acessos`:

```python
def calcular_acessos(email: str, time: str, nivel: str) -> list[Acesso]:
    """Soma os blocos todos + por_time[time] + por_nivel[nivel], sem repetir recurso."""
    politica = carregar_politica()
    blocos = [politica["todos"], politica["por_time"][time], politica["por_nivel"][nivel]]
    sensiveis = politica["sensiveis"]
```

E o nó que a chama, `aplicar_politica` em `esteira/workflow.py`:

```python
    email = gerar_email(pedido["pessoa"])
    acessos = calcular_acessos(email, pedido["time"], pedido["nivel"])
```

O modelo só extrai time, cargo e nível do texto. Antes de chegar aqui, `conferir` troca o que ele extraiu pelos ids do diretório e, se algum não existe, pergunta ao RH. A lista de acessos sai só de `dados/politica.json`; o agente não tem ferramenta nem vê a política, então não tem como acrescentar ou tirar um acesso. O e-mail também é calculado em código (`gerar_email`).

### 2. Nada sensível sem o gestor

`esteira/workflow.py`. Os ramos dos sistemas filtram os sensíveis, em `ramo_do_sistema`:

```python
        meus = [a for a in acessos if a["sistema"] == sistema and not a["sensivel"]]
```

E só o ramo `aprovacao` (`aprovar_sensiveis`) cria os sensíveis, depois da resposta do gestor:

```python
    resposta = ctx.resume_inputs.get("aprovacao")
    if resposta is None:
        yield RequestInput(
            interrupt_id="aprovacao",
            ...
    aprovado = resposta.get("aprovado") is True
    ...
    if not aprovado:
        yield {**vazio, "decisao": False}
        return
```

O que é sensível vem do bloco `sensiveis` da política, marcado em `calcular_acessos`. O gestor vem do diretório, buscado por `conferir`. A aprovação só conta com `{"aprovado": true}` vindo pela rota de respostas; o modelo não participa desse ramo. A pendência fica no SQLite (`esteira/registro.py`), e `tomar_pendencia` fecha a pendência com um `UPDATE` condicional ao id, então a mesma resposta enviada de novo recebe `409`:

```python
        cursor = c.execute(
            "UPDATE pedidos SET pendencia = NULL WHERE pedido_id = ? AND json_extract(pendencia, '$.id') = ?",
            (pedido_id, pendencia_id),
        )
        if cursor.rowcount != 1:
            return None
```

### 3. Cada acesso acontece uma vez só

`esteira/sistemas.py`, método `ClienteSistemas.garantir`. Cada sistema tem a sua forma de repetir sem duplicar:

```python
        async def email_() -> str:
            r = await self._chamar("POST", "/email/contas", {201, 409}, json={"email": email})
            ...
        async def chat() -> str:
            r = await self._chamar("GET", f"/chat/canais/{recurso}/membros", {200})
            if any(reg["email"] == email for reg in r.json()["registros"]):
                return "ja_existia"
            r = await self._chamar(
                "POST", f"/chat/canais/{recurso}/membros", {200, 201},
                json={"email": email}, headers={"Idempotency-Key": f"{email}:{recurso}"},
            )
            ...
        async def nuvem() -> str:
            r = await self._chamar("GET", "/nuvem/papeis", {200}, params={"email": email})
            if any(a["papel"] == recurso for a in r.json()["atribuicoes"]):
                return "ja_existia"
            await self._chamar("POST", "/nuvem/papeis", {201}, json={"email": email, "papel": recurso})
```

No e-mail, `409` quer dizer que a conta já existe e conta como sucesso. No GitHub, o `PUT` já é idempotente. No chat, a chave de idempotência é fixa por pessoa e canal (`email:canal`), então uma repetição recebe o registro anterior. Na nuvem, que não tem chave, cada tentativa consulta as atribuições da pessoa antes do `POST`: um `504` que gravou e respondeu erro aparece na consulta seguinte, e o papel não é criado de novo. `_repetir` refaz a operação inteira (consulta e escrita) em `503`, `504` ou erro de rede, até 5 vezes, com esperas de 0,5, 1, 2 e 4 s. O modelo nunca chama os sistemas: quem chama é esse cliente, sempre do mesmo jeito.

### 4. Os quatro sistemas em paralelo

`esteira/workflow.py`, na construção do `Workflow`:

```python
        (aplicar_politica, (*(ramo_do_sistema(s) for s in SISTEMAS), aprovacao), juncao, concluir),
        (ramos_desligamento, juncao_desligamento, concluir_desligamento),
```

Cada sistema é um ramo do grafo, e o `JoinNode` espera todos antes de `concluir`. As chamadas são assíncronas (`httpx.AsyncClient`) e, dentro de cada ramo, os acessos do mesmo sistema também saem juntos com `asyncio.gather`. As arestas são fixas no código, então a ordem e a escolha dos sistemas não passam pelo modelo.

### 5. Desligamento não deixa sobra

`esteira/workflow.py`, `ramo_de_revogacao`, e `esteira/sistemas.py`, `ClienteSistemas.revogar`:

```python
        recursos = recursos_da_politica()
        alvos = {"github": recursos["times_github"], "chat": recursos["canais"]}.get(sistema, [None])
```

```python
        async def nuvem() -> None:
            r = await self._chamar("GET", "/nuvem/papeis", {200}, params={"email": email})
            for atribuicao in r.json()["atribuicoes"]:
                tentados.add(atribuicao["papel"])
                await self._chamar("DELETE", f"/nuvem/papeis/{atribuicao['id']}", {204, 404})
```

`recursos_da_politica` (`esteira/politica.py`) junta todos os times do GitHub e canais que aparecem na política, inclusive os sensíveis, e o ramo tenta cada um. No e-mail, GitHub e chat, o cliente consulta antes e só remove o que a pessoa tem; na nuvem, lista as atribuições da pessoa e remove cada id. `404` na remoção conta como já removido. Todas as chamadas usam o e-mail da pessoa que `conferir` buscou no diretório com `consultar_colaborador`, então outra pessoa não é tocada. As falhas passam pelo mesmo `_repetir` da admissão. Do modelo vêm só o tipo do pedido e o nome da pessoa, e o nome ainda é conferido no diretório. A lista do que revogar sai da política e do que os sistemas respondem nas consultas.

### A trilha de auditoria

`GET /pedidos/{id}/trilha` lê a tabela `trilha` de `esteira/registro.py`, em ordem. Os nós gravam cada etapa com `registro.registrar_async`: `pedido_recebido`, `pedido_extraido` (o que o agente extraiu e o que foi conferido), `pedido_estruturado`, `pergunta_rh`, `pendencia_aberta`, `resposta_rh`, `resposta_gestor`, `decisao_gestor`, `chamada_sistema` (cada chamada HTTP com método, caminho e status ou erro), `acesso`, `acesso_revogado`, `conclusao` e `erro`.

## Como rodar

### Pré-requisitos

- [uv](https://docs.astral.sh/uv/). O projeto usa Python 3.13 (`.python-version`), que o uv instala se faltar.
- Uma chave da Gemini API, criada no Google AI Studio.

### Variáveis do `.env`

```bash
cp .env.example .env
```

| Variável | O que é |
|---|---|
| `GOOGLE_API_KEY` | Chave do Google AI Studio, usada pelo agente `interpretar` |

O `.env` está no `.gitignore`.

### Instalar

```bash
uv sync
```

### Subir os serviços da Nimbus

Cada um num terminal, a partir da raiz do repositório:

```bash
uv run nimbus-sistemas     # sistemas simulados em http://localhost:8100
```

```bash
uv run nimbus-diretorio    # diretório da empresa em http://localhost:8765/mcp
```

### Subir a API

Num terceiro terminal, também a partir da raiz:

```bash
uv run --env-file .env uvicorn esteira.api:app --port 8000
```

A API responde em `http://localhost:8000`. Pedidos, pendências e trilha ficam em `var/esteira.db`; para começar do zero, pare a API e apague esse arquivo.

### Exemplo

```bash
curl -s -X POST http://localhost:8000/pedidos \
  -H 'Content-Type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'
```

```bash
uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
```

Para responder a uma pendência, use o `pendencia.id` devolvido pelo pedido:

```bash
curl -s -X POST http://localhost:8000/pedidos/<pedido_id>/respostas \
  -H 'Content-Type: application/json' \
  -d '{"pendencia_id": "<id da pendência>", "resposta": {"aprovado": true}}'
```

Para uma pendência `dado_faltante`, a resposta é `{"texto": "..."}`.
