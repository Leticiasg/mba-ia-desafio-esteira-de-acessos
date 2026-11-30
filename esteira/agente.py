"""Agente que lê o pedido do RH e devolve o pedido estruturado.

Ele não tem ferramentas e não decide acesso nem existência no diretório:
só transcreve o que o texto diz. Quem confere no diretório é o nó de código.
"""

from typing import Literal

from google.adk.agents import LlmAgent
from google.adk.models.google_llm import Gemini
from google.genai import types
from pydantic import BaseModel, Field

# 429 (cota) e 503 (alta demanda) do Gemini: até 5 tentativas, esperas de 5, 10, 20 e 30 s.
MODELO = Gemini(
    model="gemini-3.5-flash-lite",
    retry_options=types.HttpRetryOptions(attempts=5, initial_delay=5, max_delay=30, http_status_codes=[429, 503]),
)


class PedidoExtraido(BaseModel):
    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="admissao ou desligamento; null se o texto não disser"
    )
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito; null se não houver")
    time: str | None = Field(default=None, description="nome do time como escrito no texto, sem 'time de'; null se não houver")
    cargo: str | None = Field(default=None, description="id do cargo da lista recebida; null se o texto não disser")
    nivel: str | None = Field(default=None, description="id do nível da lista recebida; null se o texto não disser")


INSTRUCAO = """Você lê pedidos do RH da Nimbus e preenche o pedido estruturado.

A entrada traz as mensagens do RH, em ordem, e as listas de cargos e níveis do diretório.
As mensagens seguintes completam ou corrigem as anteriores.

Regras:
- Preencha só o que o texto diz. Se um dado não aparece, use null. Nunca deduza nem invente.
- cargo e nivel: use o id da lista correspondente ao que o texto diz, sem importar gênero ou acento
  (por exemplo, "engenheira" corresponde a "engenheiro", "plena" a "pleno", "sênior" a "senior").
  Se o texto citar um cargo ou nível que não está na lista, use null.
- time: copie o nome do time como o texto escreve, sem conferir se existe.
- Em desligamento, preencha só tipo e pessoa.
"""

interpretar = LlmAgent(
    name="interpretar",
    model=MODELO,
    instruction=INSTRUCAO,
    output_schema=PedidoExtraido,
    include_contents="none",
)
