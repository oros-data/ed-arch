---
name: normalize-crm
description: Guia para adicionar uma fonte de CRM (webhook de negócios, contatos, etapas do funil) ao processor do ed-arch, escrevendo o módulo em processor/sources, o teste golden e o exemplo anonimizado. Use quando o aluno pedir para normalizar um novo CRM.
---

# Normalizar uma fonte de CRM

Este guia é para quem, junto com um agente de código, quer adicionar um CRM novo
(Pipedrive, RD Station, HubSpot, um webhook caseiro...) ao `processor`. No fim,
o payload bruto que o receiver guardou vira uma lista de **eventos normalizados**
(`lib/domain/normalized.py`), o mesmo contrato que todos os serviços seguintes
leem. O exemplo de referência é `processor/sources/pixel.py`.

> **Modelagem.** O módulo da fonte só produz eventos normalizados, com o que é
> do CRM (deal, etapa, valor, funil) nas `event_properties`. As tabelas
> específicas de CRM que guardam o estado (deals, etapas, contatos) estão
> sugeridas no Passo 7. Este guia não cria tabelas nem migrations por você.
> Como o processor grava os dados por **tipo** de plataforma (`sources.type`)
> e como adicionar o tipo `crm` está no guia
> [`scale-platform-types`](../scale-platform-types/SKILL.md).

## Antes de começar: o que já existe

- `processor/sources/<fonte>.py`: um módulo por fonte, com uma função pura
  `normalize(receipt)`. O módulo é descoberto sozinho pelo nome do arquivo.
- `processor/payload.py`: os ajudantes `parse_body`, `lookup`, `fan_out`,
  `canonical_names` e `build_event`.
- `lib/domain/identifiers.py`: os tipos de identificador (lista fechada).
- `lib/domain/events.py`: o catálogo de nomes canônicos de evento.
- `tests/processor/sources/<fonte>/`: payloads anonimizados, saídas esperadas
  (golden) e testes focados. Veja a pasta `pixel/`.

## Passo 1: ler um payload de exemplo anonimizado

1. Peça ao aluno um corpo de webhook real **já anonimizado** (ou anonimize você).
   Regras do repositório para todo fixture: e-mails sintéticos em `example.com`,
   telefones fictícios, nenhum nome ou id real, IPs só nas faixas de
   documentação (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24), nenhum token,
   cookie, `fbp` ou `fbc` verdadeiros.
2. Liste os caminhos JSON (`deal.stage`, `contact.email`) e responda:
   - Qual campo é o **nome bruto do evento** (`event`, `type`, `action`)?
   - Qual campo é o **horário** do evento e em que formato (ISO 8601 com offset,
     epoch, texto sem fuso)?
   - Um corpo traz **um evento ou uma lista** (`changes: [...]`)? Lista vira um
     evento por elemento com `fan_out`; um objeto só vira um evento.
   - Quais campos identificam a **pessoa** (e-mail, telefone, ids do CRM)?
   - Quais descrevem o **negócio** (id, valor, moeda, funil, etapa)?
3. Anote o que você **não** vai ler ainda no docstring do módulo, como o
   `pixel.py` faz.

## Passo 2: como o módulo mapeia payload para eventos e identificadores

O módulo só lê o JSON com código comum e entrega o que achou para
`build_event`, que aplica as regras compartilhadas:

- **Identificadores** são pares `(tipo, valor bruto)`. O tipo precisa existir em
  `IDENTIFIER_TYPES`: `email` e `phone` são **duros** (`is_hard`: o mesmo valor
  em dois registros significa a mesma pessoa); `anon_id`, `fbp`, `fbc`, `gclid`
  e `ip` são **suaves** (só sugerem). `build_event` normaliza cada valor (e-mail
  em minúsculas, telefone só dígitos com `+` inicial) e **descarta** o que não
  serve ou se repete. CRM normalmente entrega `email` e `phone`.
- **Tipo desconhecido nunca é criado automaticamente.** Um campo como
  `cpf` ou `crm_contact_id` não vira identificador por conta própria: usar um
  tipo fora da lista levanta `ValueError`. Guarde o id do CRM como propriedade.
  Só proponha um tipo novo em `lib/domain/identifiers.py` (e, para o banco,
  via `db/identifier_types.py`) com a aprovação do dono do projeto.
- **Nomes de evento**: o módulo declara um mapa `nome bruto -> nome canônico`
  com `canonical_names({...})`. Todo nome canônico precisa estar em
  `EVENT_NAMES` de `lib/domain/events.py`; um nome fora do catálogo levanta
  `ValueError`. Só acrescente ali nomes que a fonte realmente emite.
- **Nome bruto não mapeado** (ou ausente) vira o evento reservado `unmapped`, e
  o nome original fica em `event_properties.raw_event_name`, então nada se
  perde. Uma fonte sem módulo também gera um `unmapped`.
- **Propriedades**: `event_properties` descreve o evento (negócio, etapa, valor);
  `user_properties` descreve a pessoa (nome). Valores `None` são omitidos.
  Prefixe os nomes (`deal_`, `crm_contact_`) para não colidir com outras fontes.

## Passo 3: como o `event_time` é resolvido

Passe o valor da fonte em `event_time=` e o caminho em `event_time_path=`.
`build_event` usa o horário da fonte **somente** se for um ISO 8601 com fuso
(convertido para UTC); caso contrário usa `received_at`. Se o valor existia mas
não pôde ser lido, `event_time_issue` guarda o **caminho** (nunca o valor) para
o log. Epoch, texto sem offset e campos ausentes caem em `received_at`; não
invente conversões sem confirmar o fuso com o aluno. Todos os horários do
projeto são UTC.

## Passo 4: escrever o módulo

Nome do arquivo = slug da URL do receiver com `-` trocado por `_`
(`rd-station` -> `rd_station.py`). Estilo do repositório: funcional (funções e
constantes de módulo), docstrings no módulo e na função, **sem comentários `#`**,
nomes em inglês.

## Exemplo completo: webhook genérico de negócio (deal)

Payload inventado e anonimizado, `tests/processor/sources/crm_example/payloads/deal_stage_changed.json`:

```json
{
  "event": "deal.stage_changed",
  "occurred_at": "2026-10-22T19:30:05-03:00",
  "deal": {
    "id": "deal_1001",
    "title": "Plano anual - Empresa Exemplo",
    "amount": 4800.0,
    "currency": "BRL",
    "pipeline": "vendas",
    "stage": "negociacao",
    "previous_stage": "proposta"
  },
  "contact": {
    "id": "contact_2002",
    "name": "Pessoa Exemplo",
    "email": " Pessoa.Exemplo@Example.COM ",
    "phone": "+55 (11) 91234-5678"
  }
}
```

Primeiro, os nomes canônicos novos em `lib/domain/events.py`:

```python
EVENT_NAMES = frozenset(
    {"page_view", "deal_created", "deal_stage_changed", "deal_won", "deal_lost"}
)
```

Depois o módulo `processor/sources/crm_example.py`:

```python
"""Normalize receipts of the crm_example source, a generic CRM deal webhook.

One receipt is one deal event and yields exactly one normalized event. The body
is {"event", "occurred_at", "deal": {...}, "contact": {...}}:

- event is the raw event name; see EVENT_NAMES for the mapped ones.
- occurred_at is ISO 8601 with an offset; without a usable one the event takes
  received_at.
- deal fields are event properties prefixed deal_; the module only builds the
  normalized event, and writing deals and stages to CRM tables is a later step.
- contact.name and contact.id are user properties; contact.email and
  contact.phone are the hard identifiers.
"""

from collections.abc import Mapping
from typing import Any

from lib.domain.normalized import NormalizedEvent
from processor.payload import build_event, canonical_names, lookup, parse_body

EVENT_NAMES = canonical_names(
    {
        "deal.created": "deal_created",
        "deal.stage_changed": "deal_stage_changed",
        "deal.won": "deal_won",
        "deal.lost": "deal_lost",
    }
)
EVENT_TIME_PATH = "occurred_at"
DEAL_PROPERTIES = ("id", "title", "amount", "currency", "pipeline", "stage", "previous_stage")
CONTACT_PROPERTIES = ("id", "name")
IDENTIFIER_FIELDS = (("email", "email"), ("phone", "phone"))


def normalize(receipt: Mapping[str, Any]) -> list[NormalizedEvent]:
    """Return the one normalized event of a CRM deal webhook receipt."""
    body = parse_body(receipt.get("body"))
    deal = lookup(body, "deal")
    contact = lookup(body, "contact")
    return [
        build_event(
            receipt,
            0,
            raw_name=lookup(body, "event"),
            names=EVENT_NAMES,
            event_time=lookup(body, EVENT_TIME_PATH),
            event_time_path=EVENT_TIME_PATH,
            event_properties={f"deal_{name}": lookup(deal, name) for name in DEAL_PROPERTIES},
            user_properties={f"crm_contact_{name}": lookup(contact, name) for name in CONTACT_PROPERTIES},
            identifiers=[(kind, lookup(contact, field)) for field, kind in IDENTIFIER_FIELDS],
        )
    ]
```

Se o webhook mandasse uma lista (`"changes": [...]`), troque o corpo por
`for position, change in enumerate(fan_out(body, "changes"))` e passe
`position` em vez de `0`.

## Passo 5: `python -m processor.inspect`

Roda o mesmo código do processor sobre um arquivo, sem Firestore, Pub/Sub nem
rede, e imprime os eventos normalizados em JSON (com todos os valores: use só
arquivos anonimizados):

```bash
python -m processor.inspect crm_example \
  tests/processor/sources/crm_example/payloads/deal_stage_changed.json \
  --project acme --received-at 2026-10-22T22:42:20Z
```

Saída para o exemplo acima (resumida; o horário -03:00 virou UTC, o e-mail foi
normalizado e o telefone ficou só com dígitos):

```json
[
  {
    "event": {"name": "deal_stage_changed", "event_time": "2026-10-22T22:30:05+00:00", "source": "crm_example", "...": "..."},
    "event_properties": {"deal_id": "deal_1001", "deal_amount": 4800.0, "deal_pipeline": "vendas", "deal_stage": "negociacao", "deal_previous_stage": "proposta", "...": "..."},
    "user_properties": {"crm_contact_id": "contact_2002", "crm_contact_name": "Pessoa Exemplo"},
    "identifiers": [
      {"type": "email", "value": "pessoa.exemplo@example.com", "event_time": "2026-10-22T22:30:05+00:00"},
      {"type": "phone", "value": "+5511912345678", "event_time": "2026-10-22T22:30:05+00:00"}
    ],
    "event_time_issue": ""
  }
]
```

Teste também os casos de borda trocando o payload: um `event` novo como
`deal.archived` deve sair `unmapped` com `raw_event_name: "deal.archived"`; um
e-mail inválido ou telefone curto deve sumir de `identifiers`; um `occurred_at`
sem offset deve usar `received_at` e preencher `event_time_issue`.

## Passo 6: teste golden com payload anonimizado

1. Salve cada caso em `tests/processor/sources/<fonte>/payloads/<caso>.json`
   (anonimizado, veja o Passo 1). Cubra no mínimo: o evento feliz, um nome bruto
   não mapeado e valores inutilizáveis (e-mail inválido, horário ruim).
2. Gere o esperado com **exatamente** estes parâmetros, que o teste usa:

   ```bash
   python -m processor.inspect <fonte> tests/processor/sources/<fonte>/payloads/<caso>.json \
     --project acme --received-at 2026-10-22T22:42:20Z \
     > tests/processor/sources/<fonte>/expected/<caso>.json
   ```

3. **Revise** o JSON gerado linha a linha antes de salvar: ele vira a verdade
   do teste.
4. `tests/processor/sources/test_golden.py` compara cada payload com seu
   `expected/` e exige pelo menos um caso por módulo. Acrescente testes
   focados em `tests/processor/sources/<fonte>/test_<fonte>.py` (modelo:
   `pixel/test_pixel.py`, que usa a fixture `make_receipt`).
5. Atualize a asserção de `tests/processor/sources/test_discovery.py` (o mapa
   `SOURCES` lista todos os módulos) e rode tudo:

   ```bash
   pip install -r tests/requirements.txt
   python -m pytest tests/processor tests/lib
   ```

## Passo 7: tabelas específicas de CRM (sugestão de modelagem)

Deals e etapas **não** ficam só em `event_properties`: um CRM tem entidades com
estado (um deal muda de etapa, de dono, de valor), e isso se consulta melhor em
tabelas próprias do que em JSONB solto. A sugestão abaixo vem do repositório
`omni-crm` (`models.py` e `migrations/versions/0001_create_crm_schema.py`),
adaptada às convenções do ed-arch. O evento normalizado continua sendo gerado
pelo módulo da fonte (Passos 1 a 6); as tabelas guardam o **estado** do CRM e o
evento guarda o **fato** que o mudou.

> **Tabelas só por Alembic.** No ed-arch toda tabela é criada declarando-a em
> `db/models.py` e rodando `alembic revision --autogenerate`, validando com
> `alembic check`. Nunca escreva a migration à mão (só é permitido apagar as
> linhas de comentário `# ###` do Alembic), nunca passe `--rev-id` (o id
> sequencial `0001`, `0002`... é atribuído por `migrations/env.py`) e, se outra
> branch criou o mesmo número, regenere a sua depois de atualizar a partir de
> `dev`. Toda tabela nova leva `created_at` e `updated_at` (`timestamptz`, UTC)
> e `info=UPDATED_AT_TRIGGER`. Os comandos estão em `docs/database.md`, seção "Database
> migrations".

### Tabelas sugeridas

Todas com `id` UUID, `created_at` e `updated_at`. As entidades sincronizadas
com o CRM têm ainda `source_id` (FK para `sources`, a fonte que as trouxe),
`ref_id` (o id do próprio CRM, texto), `is_active` (exclusão lógica) e
`UNIQUE (source_id, ref_id)`: é essa chave que torna o upsert idempotente.

| Tabela | Colunas principais | Relações |
| --- | --- | --- |
| `crm_users` | `name`, `email`, `phone`, `role`, `team` | vendedores e donos do CRM. Não é a `users` do ed-arch (pessoas com identificadores): chame de `crm_users` para não colidir |
| `pipelines` | `name` | 1 pipeline tem N `stages` |
| `stages` | `name`, `position`, `probability` | `pipeline_id` -> `pipelines` |
| `contacts` | `name`, `email`, `phone`, `source` | `owner_user_id` -> `crm_users`; `user_id` -> `users` do ed-arch (a pessoa resolvida pelos identificadores `email` e `phone`) |
| `companies` | `name`, `domain`, `document` | `owner_user_id` -> `crm_users` |
| `deals` | `title`, `amount`, `currency`, `status` (`open`, `won` ou `lost`), `closed_at`, `lost_reason`, `expected_close_at` | `pipeline_id` -> `pipelines`, `stage_id` -> `stages`, `owner_user_id` -> `crm_users` |
| `deals_contacts`, `deals_companies`, `contacts_companies` | `is_primary`, `attached_at`, `detached_at`, `is_active` | N:N com histórico: várias linhas ao longo do tempo, mas um índice único parcial (`WHERE is_active`) permite só um vínculo ativo por par |
| `deals_users` | `attached_at`, `detached_at`, `is_active` | N:N entre deals e `crm_users` |
| `deal_fields`, `contact_fields`, `company_fields` | `name`, `type`, `options` (JSONB) | definição dos campos personalizados do CRM |
| `deals_deal_fields`, `contacts_contact_fields`, `companies_company_fields` | `value` | valor de um campo personalizado; `UNIQUE (entidade_id, campo_id)` |
| `activities` | `type`, `title`, `description`, `start_at`, `due_at`, `duration`, `completed_at` | `crm_user_id`, `deal_id`, `contact_id`, `company_id` |
| `deal_stage_history` | `entered_at`, `left_at` | `deal_id` -> `deals`, `stage_id` -> `stages`, `event_id` -> `events` (a ocorrência normalizada que causou a mudança) |

Ajustes em relação ao omni-crm, por causa das convenções do ed-arch:

- `integration_id` vira `source_id`, porque aqui a fonte já é a plataforma
  (`sources.type = 'crm'`); o `project` continua vindo do recibo.
- O `crm_events` do omni-crm **não** é recriado: cada ocorrência normalizada já
  tem tabela própria no ed-arch (`events`); o catálogo de nomes canônicos é
  `event_types`. O vínculo é `deal_stage_history.event_id`. Estes são os nomes
  do PR de Postgres em andamento, que renomeia `processed_events` para
  `events` e o antigo catálogo `events` para `event_types`: este guia só vale
  depois que esse PR for mesclado.
- A chave primária segue o padrão do `db/models.py` (`gen_random_uuid()`), não
  `uuidv7()`.
- Comece pelo mínimo que o seu CRM entrega (por exemplo `pipelines`, `stages`,
  `deals`, `contacts`, `deal_stage_history`) e acrescente o resto quando houver
  payload que o alimente.

### Como um evento CRM normalizado alimenta as tabelas

O módulo da fonte (Passo 4) continua puro e só devolve eventos normalizados;
quem grava nas tabelas é o módulo do tipo `crm`,
`processor/platform_types/crm.py` (ainda não implementado), chamado pelo
núcleo `processor/store.py` na mesma transação dos eventos; o passo a passo está
no guia [`scale-platform-types`](../scale-platform-types/SKILL.md). O
mapeamento para o exemplo `deal_stage_changed`:

| Do evento normalizado | Vai para |
| --- | --- |
| `deal_id`, `deal_title`, `deal_amount`, `deal_currency` (event properties) | `deals` (`ref_id`, `title`, `amount`, `currency`), upsert por `(source_id, ref_id)` |
| `deal_pipeline`, `deal_stage` | `pipelines` e `stages` (upsert por `ref_id`) e `deals.pipeline_id` / `deals.stage_id` |
| `deal_previous_stage` + `event.event_time` | fecha a linha aberta de `deal_stage_history` (`left_at`) e abre a nova (`stage_id`, `entered_at`, `event_id`) |
| nome canônico `deal_won` / `deal_lost` | `deals.status` e `deals.closed_at` (= `event_time`) |
| identificadores `email` e `phone` | resolvem a pessoa em `users`; `contacts.user_id` aponta para ela e `deals_contacts` liga o contato ao deal |
| `user_properties` (`crm_contact_id`, `crm_contact_name`) | `contacts` (`ref_id`, `name`) |

Regras: use sempre o `event_time` do evento (não a hora da gravação) para os
campos de tempo, para que reprocessar o mesmo recibo dê o mesmo resultado;
guarde em `event_properties` o que ainda não tem coluna, sem perder dado.
Eventos `unmapped` não alteram as tabelas.

> **Escopo deste guia.** Aqui você aprende o desenho e o mapeamento. Ao criar de
> fato as tabelas, siga a caixa "Tabelas só por Alembic" acima e peça revisão
> do dono do projeto antes de abrir o PR.

## Checklist final

- [ ] Módulo com docstring, `normalize` pura, sem `#` e sem `print`/logs de valores.
- [ ] Nomes canônicos novos só em `lib/domain/events.py`, e só os que a fonte emite.
- [ ] Nenhum tipo de identificador novo criado por conta própria.
- [ ] Payloads anonimizados, golden revisado, testes passando.
- [ ] Tabelas de CRM (Passo 7) só via `db/models.py` + `alembic revision --autogenerate`, sem migration escrita à mão, gravadas pelo módulo `processor/platform_types/crm.py` (guia `scale-platform-types`); nada no receiver.
- [ ] Commit e PR para a branch `dev`.
