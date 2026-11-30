"""Registro dos pedidos e trilha de auditoria, em tabelas próprias no SQLite da sessão.

Fica em disco, então sobrevive ao reinício da API.
"""

import asyncio
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

CAMINHO_BANCO = Path(__file__).resolve().parent.parent / "var" / "esteira.db"


def _conectar() -> sqlite3.Connection:
    conexao = sqlite3.connect(CAMINHO_BANCO, timeout=30)
    conexao.row_factory = sqlite3.Row
    return conexao


def iniciar() -> None:
    CAMINHO_BANCO.parent.mkdir(parents=True, exist_ok=True)
    with _conectar() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS pedidos (
                pedido_id TEXT PRIMARY KEY,
                situacao TEXT NOT NULL,
                pendencia TEXT,          -- objeto público da pendência (JSON) ou NULL
                interrupt_id TEXT,       -- pausa do ADK que a pendência responde
                pedido TEXT,             -- pedido estruturado (JSON)
                acessos TEXT NOT NULL    -- {"criados": [...], "revogados": [...]} (JSON)
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS trilha (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                pedido_id TEXT NOT NULL,
                horario TEXT NOT NULL,
                etapa TEXT NOT NULL,
                detalhe TEXT NOT NULL
            )"""
        )


def agora() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def criar_pedido(pedido_id: str) -> None:
    with _conectar() as c:
        c.execute(
            "INSERT INTO pedidos (pedido_id, situacao, acessos) VALUES (?, 'aguardando_resposta', ?)",
            (pedido_id, json.dumps({"criados": [], "revogados": []})),
        )


def obter_pedido(pedido_id: str) -> dict[str, Any] | None:
    with _conectar() as c:
        linha = c.execute("SELECT * FROM pedidos WHERE pedido_id = ?", (pedido_id,)).fetchone()
    if linha is None:
        return None
    return {
        "pedido_id": linha["pedido_id"],
        "situacao": linha["situacao"],
        "pendencia": json.loads(linha["pendencia"]) if linha["pendencia"] else None,
        "interrupt_id": linha["interrupt_id"],
        "pedido": json.loads(linha["pedido"]) if linha["pedido"] else None,
        "acessos": json.loads(linha["acessos"]),
    }


def atualizar_pedido(pedido_id: str, **campos: Any) -> None:
    """Atualiza situacao, pendencia, interrupt_id, pedido e/ou acessos."""
    json_campos = {"pendencia", "pedido", "acessos"}
    valores = [json.dumps(v, ensure_ascii=False) if k in json_campos and v is not None else v for k, v in campos.items()]
    atribuicoes = ", ".join(f"{k} = ?" for k in campos)
    with _conectar() as c:
        c.execute(f"UPDATE pedidos SET {atribuicoes} WHERE pedido_id = ?", (*valores, pedido_id))


def tomar_pendencia(pedido_id: str, pendencia_id: str) -> dict[str, Any] | None:
    """Fecha a pendência se o id bate e devolve a pendência fechada; senão, None (vira 409).

    O UPDATE condicional garante que a mesma resposta não é aceita duas vezes.
    """
    with _conectar() as c:
        linha = c.execute(
            "SELECT pendencia, interrupt_id FROM pedidos WHERE pedido_id = ? AND json_extract(pendencia, '$.id') = ?",
            (pedido_id, pendencia_id),
        ).fetchone()
        if linha is None:
            return None
        cursor = c.execute(
            "UPDATE pedidos SET pendencia = NULL WHERE pedido_id = ? AND json_extract(pendencia, '$.id') = ?",
            (pedido_id, pendencia_id),
        )
        if cursor.rowcount != 1:
            return None
    return {**json.loads(linha["pendencia"]), "interrupt_id": linha["interrupt_id"]}


def registrar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    with _conectar() as c:
        c.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, agora(), etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
        )


async def registrar_async(pedido_id: str, etapa: str, detalhe: Any) -> None:
    """Para os nós do workflow: grava numa thread, sem travar o event loop que a sessão do ADK usa."""
    await asyncio.to_thread(registrar, pedido_id, etapa, detalhe)


def listar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _conectar() as c:
        linhas = c.execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [{"horario": l["horario"], "etapa": l["etapa"], "detalhe": json.loads(l["detalhe"])} for l in linhas]
