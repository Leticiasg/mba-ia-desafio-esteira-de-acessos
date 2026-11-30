"""Cliente do diretório da empresa, sempre pelo servidor MCP (nunca lendo o arquivo de dados)."""

from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL_DIRETORIO = "http://localhost:8765/mcp"


class ErroDiretorio(Exception):
    pass


async def consultar(ferramenta: str, **argumentos: Any) -> dict[str, Any]:
    """Chama uma ferramenta do diretório e devolve o resultado estruturado."""
    async with streamable_http_client(URL_DIRETORIO) as (leitura, escrita, _):
        async with ClientSession(leitura, escrita) as sessao:
            await sessao.initialize()
            resultado = await sessao.call_tool(ferramenta, argumentos)
    if resultado.isError or resultado.structuredContent is None:
        raise ErroDiretorio(f"{ferramenta}({argumentos}): {resultado.content}")
    return resultado.structuredContent
