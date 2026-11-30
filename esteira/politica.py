"""Política de acessos aplicada em código, a partir de dados/politica.json.

O modelo não passa por aqui: time e nível chegam já conferidos no diretório,
e a lista de acessos sai só do arquivo da política.
"""

import json
import unicodedata
from functools import cache
from pathlib import Path
from typing import TypedDict

CAMINHO_POLITICA = Path(__file__).resolve().parent.parent / "dados" / "politica.json"

# Chave do bloco na política -> sistema que atende aquele tipo de acesso.
SISTEMAS = {"times_github": "github", "canais": "chat", "papeis_nuvem": "nuvem"}


class Acesso(TypedDict):
    sistema: str  # email, github, chat ou nuvem
    recurso: str  # endereço de e-mail, time do GitHub, canal ou papel na nuvem
    sensivel: bool


@cache
def carregar_politica() -> dict:
    return json.loads(CAMINHO_POLITICA.read_text(encoding="utf-8"))


def gerar_email(nome_completo: str) -> str:
    """Primeiro nome e último sobrenome, minúsculas, sem acentos, separados por ponto."""
    partes = nome_completo.split()
    if len(partes) < 2:
        raise ValueError(f"nome sem sobrenome: {nome_completo!r}")
    sem_acento = unicodedata.normalize("NFKD", f"{partes[0]}.{partes[-1]}".casefold())
    return "".join(c for c in sem_acento if not unicodedata.combining(c)) + "@nimbus.dev"


def calcular_acessos(email: str, time: str, nivel: str) -> list[Acesso]:
    """Soma os blocos todos + por_time[time] + por_nivel[nivel], sem repetir recurso."""
    politica = carregar_politica()
    blocos = [politica["todos"], politica["por_time"][time], politica["por_nivel"][nivel]]
    sensiveis = politica["sensiveis"]

    acessos: list[Acesso] = []
    if any(bloco.get("email") for bloco in blocos):
        acessos.append({"sistema": "email", "recurso": email, "sensivel": False})
    for chave, sistema in SISTEMAS.items():
        recursos = dict.fromkeys(r for bloco in blocos for r in bloco.get(chave, []))
        for recurso in recursos:
            acessos.append(
                {"sistema": sistema, "recurso": recurso, "sensivel": recurso in sensiveis.get(chave, [])}
            )
    return acessos


def recursos_da_politica() -> dict[str, list[str]]:
    """Todos os times do GitHub e canais que aparecem na política, para revogar no desligamento."""
    politica = carregar_politica()
    blocos = [politica["todos"], *politica["por_time"].values(), *politica["por_nivel"].values()]
    return {
        chave: list(dict.fromkeys(r for bloco in blocos for r in bloco.get(chave, [])))
        for chave in ("times_github", "canais")
    }
