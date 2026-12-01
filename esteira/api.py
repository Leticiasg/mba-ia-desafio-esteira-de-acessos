"""API da esteira de acessos. Sobe com:

    uv run --env-file .env uvicorn esteira.api:app --port 8000

Cada chamada roda o workflow até ele concluir ou parar esperando uma resposta humana.
"""

import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import BaseModel, Field

from esteira import registro
from esteira.workflow import SISTEMAS, workflow

APP, USUARIO = "esteira", "rh"
estado: dict[str, Any] = {}


@asynccontextmanager
async def lifespan(_: FastAPI):
    registro.iniciar()
    sessoes = SqliteSessionService(str(registro.CAMINHO_BANCO))
    estado["sessoes"] = sessoes
    estado["runner"] = Runner(app=App(name=APP, root_agent=workflow), session_service=sessoes)
    yield


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=lifespan)


class NovoPedido(BaseModel):
    texto: str = Field(min_length=1)


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


def publico(pedido_id: str) -> dict[str, Any]:
    p = registro.obter_pedido(pedido_id)
    if p is None:
        raise HTTPException(status_code=404, detail="pedido não encontrado")
    return {k: p[k] for k in ("pedido_id", "situacao", "pendencia", "pedido", "acessos")}


async def executar(pedido_id: str, mensagem: types.Content, id_anterior: str | None = None) -> None:
    """Roda o workflow e grava no registro a situação, a pendência e os acessos."""
    pausa, erro = None, None
    try:
        async for evento in estado["runner"].run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
            if evento.error_code:
                erro = f"{evento.error_code}: {evento.error_message}"
            for chamada in evento.get_function_calls():
                if chamada.name == "adk_request_input":
                    pausa = chamada
    except Exception as e:  # Gemini esgotado, MCP fora do ar etc.: o pedido termina como falhou
        erro = f"{type(e).__name__}: {e}"

    sessao = await estado["sessoes"].get_session(app_name=APP, user_id=USUARIO, session_id=pedido_id)
    st = sessao.state
    # Antes de concluir (esperando o gestor), os criados vêm dos ramos de sistema que já terminaram.
    parciais = [item for s in SISTEMAS for item in st.get(f"criados_{s}", [])]
    campos: dict[str, Any] = {
        "pedido": st.get("pedido"),
        "acessos": {"criados": st.get("criados", parciais), "revogados": st.get("revogados", [])},
        "pendencia": None,
        "interrupt_id": None,
    }
    if erro:
        registro.registrar(pedido_id, "erro", {"erro": erro})
        campos["situacao"] = "falhou"
    elif pausa:
        args = pausa.args or {}
        payload = args.get("payload") or {}
        if payload.get("tipo") == "aprovacao":
            pendencia = {
                "id": uuid.uuid4().hex,
                "tipo": "aprovacao",
                "mensagem": args.get("message"),
                "gestor": {"nome": payload["gestor"]["nome"], "email": payload["gestor"]["email"]},
                "sensiveis": payload["sensiveis"],
            }
        else:
            # A pergunta ao RH mantém o mesmo id enquanto o dado não chega válido.
            pendencia = {"id": id_anterior or uuid.uuid4().hex, "tipo": "dado_faltante", "mensagem": args.get("message")}
        registro.registrar(pedido_id, "pendencia_aberta", pendencia)
        campos.update(situacao="aguardando_resposta", pendencia=pendencia, interrupt_id=pausa.id)
    else:
        campos["situacao"] = st.get("situacao", "falhou")
    registro.atualizar_pedido(pedido_id, **campos)


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
    pedido_id = uuid.uuid4().hex
    registro.criar_pedido(pedido_id)
    registro.registrar(pedido_id, "pedido_recebido", {"texto": corpo.texto})
    await estado["sessoes"].create_session(app_name=APP, user_id=USUARIO, session_id=pedido_id)
    await executar(pedido_id, types.Content(role="user", parts=[types.Part(text=corpo.texto)]))
    return publico(pedido_id)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder(pedido_id: str, corpo: Resposta) -> dict[str, Any]:
    atual = publico(pedido_id)["pendencia"]
    if atual is None or atual["id"] != corpo.pendencia_id:
        raise HTTPException(status_code=409, detail="não existe pendência com esse id nesse pedido")
    if atual["tipo"] == "aprovacao" and not isinstance(corpo.resposta.get("aprovado"), bool):
        raise HTTPException(status_code=422, detail='a resposta de aprovação é {"aprovado": true} ou {"aprovado": false}')
    if atual["tipo"] == "dado_faltante" and not str(corpo.resposta.get("texto") or "").strip():
        raise HTTPException(status_code=422, detail='a resposta ao RH é {"texto": "..."}')

    pendencia = registro.tomar_pendencia(pedido_id, corpo.pendencia_id)
    if pendencia is None:
        raise HTTPException(status_code=409, detail="não existe pendência com esse id nesse pedido")
    etapa = "resposta_gestor" if pendencia["tipo"] == "aprovacao" else "resposta_rh"
    registro.registrar(pedido_id, etapa, {"pendencia_id": pendencia["id"], "resposta": corpo.resposta})

    retomada = types.Content(
        role="user",
        parts=[types.Part(function_response=types.FunctionResponse(
            id=pendencia["interrupt_id"], name="adk_request_input", response=corpo.resposta
        ))],
    )
    id_anterior = pendencia["id"] if pendencia["tipo"] == "dado_faltante" else None
    await executar(pedido_id, retomada, id_anterior)
    return publico(pedido_id)


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
    return publico(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    publico(pedido_id)  # 404 se não existe
    return registro.listar_trilha(pedido_id)
