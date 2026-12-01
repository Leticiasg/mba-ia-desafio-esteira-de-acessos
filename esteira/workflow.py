"""Workflow da esteira: o agente lê o pedido, o código confere no diretório e aplica a política,
e os quatro sistemas são atendidos em paralelo."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from google.adk import Event
from google.adk.agents.context import Context
from google.adk.events.request_input import RequestInput
from google.adk.workflow import START, FunctionNode, JoinNode, Workflow
from google.genai import types

from esteira import registro
from esteira.agente import interpretar
from esteira.diretorio import consultar
from esteira.politica import Acesso, calcular_acessos, gerar_email, recursos_da_politica
from esteira.sistemas import URL_SISTEMAS, ClienteSistemas, FalhaSistema

SISTEMAS = ("email", "github", "chat", "nuvem")


def _anotador(ctx: Context, chamadas: list[dict[str, Any]]):
    """Guarda cada chamada HTTP na saída do ramo e na trilha do pedido."""

    async def anotar(chamada: dict[str, Any]) -> None:
        item = {"sistema": chamada["caminho"].split("/")[1], **chamada}
        chamadas.append(item)
        await registro.registrar_async(ctx.session.id, "chamada_sistema", item)

    return anotar


def _texto(node_input: Any) -> str:
    if isinstance(node_input, types.Content):
        return "".join(p.text or "" for p in node_input.parts or [])
    if isinstance(node_input, dict):
        return str(node_input.get("texto", ""))
    return str(node_input)


async def preparar_entrada(ctx: Context, node_input: Any) -> str:
    """Junta o pedido e as respostas do RH, e busca no diretório (MCP) as listas de cargos e níveis."""
    textos = [*ctx.state.get("textos", []), _texto(node_input)]
    ctx.state["textos"] = textos
    listas = await consultar("listar_cargos")
    ctx.state["cargos"] = [c["id"] for c in listas["cargos"]]
    ctx.state["niveis"] = listas["niveis"]
    mensagens = "\n".join(f"{i}. {t}" for i, t in enumerate(textos, 1))
    cargos = "\n".join(f"- {c['id']}: {c['nome']}" for c in listas["cargos"])
    return f"Mensagens do RH:\n{mensagens}\n\nCargos (id: nome):\n{cargos}\n\nNíveis (id): {', '.join(listas['niveis'])}"


async def conferir(ctx: Context, node_input: dict[str, Any]) -> AsyncGenerator[Event, None]:
    """Nó de código: confere no diretório (MCP) o que o agente extraiu e decide o caminho."""
    ctx.state["extraido"] = node_input
    tipo, pessoa = node_input.get("tipo"), node_input.get("pessoa")
    quem = pessoa or "a pessoa"
    perguntas: list[str] = []
    if not tipo:
        perguntas.append("O pedido é de admissão ou de desligamento?")
    if not pessoa:
        perguntas.append("Qual é o nome completo da pessoa?")

    # Só entra no pedido o que foi conferido; o resto fica null até o RH responder.
    pedido: dict[str, Any] = {"tipo": tipo, "pessoa": pessoa}
    if tipo == "admissao":
        pedido.update(time=None, cargo=None, nivel=None)
    if tipo == "desligamento" and pessoa:
        colaborador = await consultar("consultar_colaborador", nome_ou_email=pessoa)
        if colaborador.get("encontrado") and colaborador.get("situacao") == "ativo":
            pedido["pessoa"] = colaborador["nome"]
            ctx.state["email"] = colaborador["email"]
        else:
            pedido["pessoa"] = None
            perguntas.append(f"{pessoa} não aparece como colaborador ativo no diretório. Quem deve ser desligado?")
    elif tipo == "admissao":
        time = node_input.get("time")
        if not time:
            perguntas.append(f"Qual é o time de {quem}?")
        else:
            achado = await consultar("consultar_time", nome_ou_id=time)
            if achado.get("encontrado"):
                pedido["time"] = achado["id"]
                ctx.state["gestor"] = achado["gestor"]
            else:
                perguntas.append(f"O time {time} não existe no diretório. Qual é o time de {quem}?")
        cargo, nivel = node_input.get("cargo"), node_input.get("nivel")
        if cargo in ctx.state["cargos"]:
            pedido["cargo"] = cargo
        else:
            perguntas.append(f"Qual é o cargo de {quem}?")
        if nivel in ctx.state["niveis"]:
            pedido["nivel"] = nivel
        else:
            perguntas.append(f"Qual é o nível de {quem} (júnior, pleno ou sênior)?")

    await registro.registrar_async(ctx.session.id, "pedido_extraido", {"extraido": node_input, "conferido": pedido})
    ctx.state["pedido"] = pedido
    if perguntas:
        yield Event(output={"mensagem": " ".join(perguntas)}, route="perguntar")
        return
    await registro.registrar_async(ctx.session.id, "pedido_estruturado", pedido)
    yield Event(output=pedido, route=tipo)


async def perguntar_rh(ctx: Context, node_input: dict[str, Any]) -> AsyncGenerator[RequestInput, None]:
    """Pausa e pergunta ao RH. A resposta vira a entrada de preparar_entrada (volta ao agente)."""
    ctx.state["pergunta"] = node_input["mensagem"]
    await registro.registrar_async(ctx.session.id, "pergunta_rh", {"mensagem": node_input["mensagem"]})
    yield RequestInput(
        interrupt_id=f"rh-{len(ctx.state['textos'])}",  # único por volta do laço
        message=node_input["mensagem"],
        payload={"tipo": "dado_faltante"},
    )


def aplicar_politica(ctx: Context, pedido: dict[str, Any]) -> dict[str, Any]:
    """Nó de código: a lista de acessos sai só de dados/politica.json, a partir do time e do nível."""
    email = gerar_email(pedido["pessoa"])
    acessos = calcular_acessos(email, pedido["time"], pedido["nivel"])
    ctx.state["email"] = email
    ctx.state["acessos"] = acessos
    return {"email": email, "acessos": acessos}


async def _registrar_resultados(ctx: Context, resultados: list[dict[str, Any]]) -> None:
    for resultado in resultados:
        await registro.registrar_async(ctx.session.id, "acesso", resultado)


def ramo_do_sistema(sistema: str) -> FunctionNode:
    """Um nó por sistema: cria os acessos não sensíveis daquele sistema."""

    async def provisionar(ctx: Context, email: str, acessos: list[Acesso]) -> dict[str, Any]:
        chamadas: list[dict[str, Any]] = []
        meus = [a for a in acessos if a["sistema"] == sistema and not a["sensivel"]]
        async with httpx.AsyncClient(base_url=URL_SISTEMAS) as http:
            cliente = ClienteSistemas(http, _anotador(ctx, chamadas))
            try:
                resultados = await asyncio.gather(*(cliente.garantir(email, a) for a in meus))
                await _registrar_resultados(ctx, resultados)
                # Uma chave por sistema, porque os ramos rodam juntos; a API usa enquanto o gestor não responde.
                ctx.state[f"criados_{sistema}"] = [{"sistema": r["sistema"], "recurso": r["recurso"]} for r in resultados]
                return {"sistema": sistema, "resultados": resultados, "chamadas": chamadas, "falha": None}
            except FalhaSistema as erro:
                return {"sistema": sistema, "resultados": [], "chamadas": chamadas, "falha": str(erro)}

    return FunctionNode(func=provisionar, name=sistema)


async def aprovar_sensiveis(
    ctx: Context, email: str, acessos: list[Acesso], gestor: dict[str, Any]
) -> AsyncGenerator[Any, None]:
    """Quinto ramo: espera o gestor do time e só então cria os sensíveis.

    A pausa vale só para este ramo; os quatro sistemas seguem com os não sensíveis.
    """
    sensiveis = [a for a in acessos if a["sensivel"]]
    vazio = {"sistema": "aprovacao", "resultados": [], "chamadas": [], "falha": None}
    if not sensiveis:
        yield {**vazio, "decisao": None}
        return
    resposta = ctx.resume_inputs.get("aprovacao")
    if resposta is None:
        yield RequestInput(
            interrupt_id="aprovacao",
            message=f"{gestor['nome']}, aprova os acessos sensíveis de {email}?",
            payload={
                "tipo": "aprovacao",
                "gestor": gestor,
                "sensiveis": [{"sistema": a["sistema"], "recurso": a["recurso"]} for a in sensiveis],
            },
        )
        return
    aprovado = resposta.get("aprovado") is True
    ctx.state["decisao_gestor"] = {"gestor": gestor["nome"], "aprovado": aprovado}
    await registro.registrar_async(ctx.session.id, "decisao_gestor", {"gestor": gestor, "aprovado": aprovado, "resposta": resposta})
    if not aprovado:
        yield {**vazio, "decisao": False}
        return
    chamadas: list[dict[str, Any]] = []
    async with httpx.AsyncClient(base_url=URL_SISTEMAS) as http:
        cliente = ClienteSistemas(http, _anotador(ctx, chamadas))
        try:
            resultados = await asyncio.gather(*(cliente.garantir(email, a) for a in sensiveis))
            await _registrar_resultados(ctx, resultados)
            yield {**vazio, "resultados": resultados, "chamadas": chamadas, "decisao": True}
        except FalhaSistema as erro:
            yield {**vazio, "chamadas": chamadas, "falha": str(erro), "decisao": True}


async def concluir(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Junta o resultado dos ramos e decide a situação do pedido."""
    ramos = list(node_input.values())
    falhas = [r["falha"] for r in ramos if r["falha"]]
    criados = [{"sistema": x["sistema"], "recurso": x["recurso"]} for r in ramos for x in r["resultados"]]
    ctx.state["situacao"] = "falhou" if falhas else "concluido"
    ctx.state["criados"] = criados
    await registro.registrar_async(ctx.session.id, "conclusao", {"situacao": ctx.state["situacao"], "criados": criados, "falhas": falhas})
    return {"situacao": ctx.state["situacao"], "criados": criados, "falhas": falhas}


def ramo_de_revogacao(sistema: str) -> FunctionNode:
    """Um nó por sistema no desligamento: tira tudo da pessoa, inclusive os sensíveis.

    GitHub e chat não têm consulta "tudo desta pessoa", então o ramo percorre os times
    e os canais que aparecem na política.
    """

    async def revogar(ctx: Context, email: str) -> dict[str, Any]:
        chamadas: list[dict[str, Any]] = []
        recursos = recursos_da_politica()
        alvos = {"github": recursos["times_github"], "chat": recursos["canais"]}.get(sistema, [None])
        async with httpx.AsyncClient(base_url=URL_SISTEMAS) as http:
            cliente = ClienteSistemas(http, _anotador(ctx, chamadas))
            try:
                listas = await asyncio.gather(*(cliente.revogar(email, sistema, alvo) for alvo in alvos))
            except FalhaSistema as erro:
                return {"sistema": sistema, "revogados": [], "chamadas": chamadas, "falha": str(erro)}
        revogados = [item for lista in listas for item in lista]
        for item in revogados:
            await registro.registrar_async(ctx.session.id, "acesso_revogado", item)
        return {"sistema": sistema, "revogados": revogados, "chamadas": chamadas, "falha": None}

    return FunctionNode(func=revogar, name=f"revogar_{sistema}")


async def concluir_desligamento(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    ramos = list(node_input.values())
    falhas = [r["falha"] for r in ramos if r["falha"]]
    revogados = [item for r in ramos for item in r["revogados"]]
    ctx.state["situacao"] = "falhou" if falhas else "concluido"
    ctx.state["revogados"] = revogados
    await registro.registrar_async(ctx.session.id, "conclusao", {"situacao": ctx.state["situacao"], "revogados": revogados, "falhas": falhas})
    return {"situacao": ctx.state["situacao"], "revogados": revogados, "falhas": falhas}


juncao = JoinNode(name="juncao")
juncao_desligamento = JoinNode(name="juncao_desligamento")
aprovacao = FunctionNode(func=aprovar_sensiveis, name="aprovacao", rerun_on_resume=True)

ramos_desligamento = tuple(ramo_de_revogacao(s) for s in SISTEMAS)

workflow = Workflow(
    name="esteira",
    edges=[
        (START, preparar_entrada, interpretar, conferir),
        (conferir, {"perguntar": perguntar_rh, "admissao": aplicar_politica, "desligamento": ramos_desligamento}),
        (perguntar_rh, preparar_entrada),
        (aplicar_politica, (*(ramo_do_sistema(s) for s in SISTEMAS), aprovacao), juncao, concluir),
        (ramos_desligamento, juncao_desligamento, concluir_desligamento),
    ],
)
