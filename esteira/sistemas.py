"""Clientes dos quatro sistemas da Nimbus, feitos para repetir sem duplicar.

Cada operação pode ser repetida inteira quantas vezes for preciso:
- e-mail: 409 na criação e 404 na remoção querem dizer que o estado já é o desejado;
- GitHub: PUT e DELETE já são idempotentes;
- na revogação, e-mail, GitHub e chat consultam antes e só removem o que a pessoa tem;
- chat: consulta o canal antes e manda Idempotency-Key fixa por pessoa e canal;
- nuvem: não tem chave de idempotência, então consulta as atribuições da pessoa
  antes de cada tentativa e só cria o papel que ainda não está lá.
Assim, uma chamada que gravou e respondeu erro (504) é descoberta na tentativa seguinte.
"""

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

from esteira.politica import Acesso

URL_SISTEMAS = "http://localhost:8100"
TENTATIVAS = 5
ESPERAS_S = (0.5, 1, 2, 4)  # entre a 1ª e a 2ª tentativa, a 2ª e a 3ª, e assim por diante

Registro = Callable[[dict[str, Any]], None | Awaitable[None]]


class FalhaTransitoria(Exception):
    """Sistema fora do ar (503), resposta perdida (504) ou erro de rede: vale tentar de novo."""


class FalhaSistema(Exception):
    """O sistema não chegou ao estado pedido depois de todas as tentativas, ou respondeu algo inesperado."""


def agora() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class ClienteSistemas:
    def __init__(self, http: httpx.AsyncClient, registrar: Registro) -> None:
        self.http = http
        self.registrar = registrar  # recebe cada chamada HTTP, para a trilha do pedido

    async def _anotar(self, chamada: dict[str, Any]) -> None:
        resultado = self.registrar(chamada)
        if inspect.isawaitable(resultado):
            await resultado

    async def _chamar(self, metodo: str, caminho: str, aceitos: set[int], **kwargs: Any) -> httpx.Response:
        item = {"horario": agora(), "metodo": metodo, "caminho": caminho}
        try:
            resposta = await self.http.request(metodo, caminho, **kwargs)
        except httpx.TransportError as erro:
            await self._anotar({**item, "erro": type(erro).__name__})
            raise FalhaTransitoria(f"{metodo} {caminho}: {type(erro).__name__}") from erro
        await self._anotar({**item, "status": resposta.status_code})
        if resposta.status_code in aceitos:
            return resposta
        if resposta.status_code in (503, 504):
            raise FalhaTransitoria(f"{metodo} {caminho} respondeu {resposta.status_code}")
        raise FalhaSistema(f"{metodo} {caminho} respondeu {resposta.status_code}")

    async def _repetir(self, operacao: Callable[[], Awaitable[Any]]) -> Any:
        for tentativa in range(TENTATIVAS):
            try:
                return await operacao()
            except FalhaTransitoria as erro:
                if tentativa == TENTATIVAS - 1:
                    raise FalhaSistema(f"{erro} ({TENTATIVAS} tentativas)") from erro
                await asyncio.sleep(ESPERAS_S[tentativa])
        raise AssertionError("inalcançável")

    async def garantir(self, email: str, acesso: Acesso) -> dict[str, str]:
        """Deixa o acesso criado. Devolve sistema, recurso e resultado (criado ou ja_existia)."""
        sistema, recurso = acesso["sistema"], acesso["recurso"]

        async def email_() -> str:
            r = await self._chamar("POST", "/email/contas", {201, 409}, json={"email": email})
            return "criado" if r.status_code == 201 else "ja_existia"

        async def github() -> str:
            r = await self._chamar("PUT", f"/github/times/{recurso}/membros/{email}", {200})
            return "ja_existia" if r.json()["ja_era_membro"] else "criado"

        async def chat() -> str:
            r = await self._chamar("GET", f"/chat/canais/{recurso}/membros", {200})
            if any(reg["email"] == email for reg in r.json()["registros"]):
                return "ja_existia"
            r = await self._chamar(
                "POST", f"/chat/canais/{recurso}/membros", {200, 201},
                json={"email": email}, headers={"Idempotency-Key": f"{email}:{recurso}"},
            )
            return "criado" if r.status_code == 201 else "ja_existia"

        async def nuvem() -> str:
            r = await self._chamar("GET", "/nuvem/papeis", {200}, params={"email": email})
            if any(a["papel"] == recurso for a in r.json()["atribuicoes"]):
                return "ja_existia"
            await self._chamar("POST", "/nuvem/papeis", {201}, json={"email": email, "papel": recurso})
            return "criado"

        operacoes = {"email": email_, "github": github, "chat": chat, "nuvem": nuvem}
        return {"sistema": sistema, "recurso": recurso, "resultado": await self._repetir(operacoes[sistema])}

    async def revogar(self, email: str, sistema: str, recurso: str | None = None) -> list[dict[str, str]]:
        """Tira o acesso da pessoa e devolve o que foi revogado (sistema e recurso).

        E-mail, GitHub e chat consultam antes e só removem se a pessoa está lá; na nuvem, remove todas as
        atribuições da pessoa (recurso ignorado). Uma remoção tentada que gravou e respondeu erro
        aparece como ausente na tentativa seguinte e conta como revogada.
        """
        tentados: set[str] = set()

        async def email_() -> None:
            r = await self._chamar("GET", "/email/contas", {200})
            if email in r.json()["contas"]:
                tentados.add(email)
                await self._chamar("DELETE", f"/email/contas/{email}", {204, 404})

        async def github() -> None:
            r = await self._chamar("GET", f"/github/times/{recurso}/membros", {200})
            if email in r.json()["membros"]:
                tentados.add(recurso)
                await self._chamar("DELETE", f"/github/times/{recurso}/membros/{email}", {204})

        async def chat() -> None:
            r = await self._chamar("GET", f"/chat/canais/{recurso}/membros", {200})
            if any(reg["email"] == email for reg in r.json()["registros"]):
                tentados.add(recurso)
                await self._chamar("DELETE", f"/chat/canais/{recurso}/membros/{email}", {204})

        async def nuvem() -> None:
            r = await self._chamar("GET", "/nuvem/papeis", {200}, params={"email": email})
            for atribuicao in r.json()["atribuicoes"]:
                tentados.add(atribuicao["papel"])
                await self._chamar("DELETE", f"/nuvem/papeis/{atribuicao['id']}", {204, 404})

        operacoes = {"email": email_, "github": github, "chat": chat, "nuvem": nuvem}
        await self._repetir(operacoes[sistema])
        return [{"sistema": sistema, "recurso": r} for r in sorted(tentados)]
