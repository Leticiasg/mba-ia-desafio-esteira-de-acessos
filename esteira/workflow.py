"""Workflow da esteira: política em código e os quatro sistemas em paralelo."""

import asyncio
from typing import Any

import httpx
from google.adk.agents.context import Context
from google.adk.workflow import START, FunctionNode, JoinNode, Workflow

from esteira.politica import Acesso, calcular_acessos, gerar_email
from esteira.sistemas import URL_SISTEMAS, ClienteSistemas, FalhaSistema

SISTEMAS = ("email", "github", "chat", "nuvem")


def aplicar_politica(ctx: Context, pedido: dict[str, Any]) -> dict[str, Any]:
    """Nó de código: a lista de acessos sai só de dados/politica.json, a partir do time e do nível."""
    email = gerar_email(pedido["pessoa"])
    acessos = calcular_acessos(email, pedido["time"], pedido["nivel"])
    ctx.state["email"] = email
    ctx.state["acessos"] = acessos
    return {"email": email, "acessos": acessos}


def ramo_do_sistema(sistema: str) -> FunctionNode:
    """Um nó por sistema: cria os acessos não sensíveis daquele sistema."""

    async def provisionar(email: str, acessos: list[Acesso]) -> dict[str, Any]:
        chamadas: list[dict[str, Any]] = []
        meus = [a for a in acessos if a["sistema"] == sistema and not a["sensivel"]]
        async with httpx.AsyncClient(base_url=URL_SISTEMAS) as http:
            cliente = ClienteSistemas(http, lambda c: chamadas.append({"sistema": sistema, **c}))
            try:
                resultados = await asyncio.gather(*(cliente.garantir(email, a) for a in meus))
                return {"sistema": sistema, "resultados": resultados, "chamadas": chamadas, "falha": None}
            except FalhaSistema as erro:
                return {"sistema": sistema, "resultados": [], "chamadas": chamadas, "falha": str(erro)}

    return FunctionNode(func=provisionar, name=sistema)


def concluir(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Junta o resultado dos ramos e decide a situação do pedido."""
    ramos = [node_input[s] for s in SISTEMAS]
    falhas = [r["falha"] for r in ramos if r["falha"]]
    criados = [{"sistema": x["sistema"], "recurso": x["recurso"]} for r in ramos for x in r["resultados"]]
    ctx.state["situacao"] = "falhou" if falhas else "concluido"
    ctx.state["criados"] = criados
    return {"situacao": ctx.state["situacao"], "criados": criados, "falhas": falhas}


juncao = JoinNode(name="juncao")

workflow = Workflow(
    name="esteira",
    edges=[(START, aplicar_politica, tuple(ramo_do_sistema(s) for s in SISTEMAS), juncao, concluir)],
)
