---
name: scale-platform-types
description: Guia de como o ed-arch escala para novos tipos de plataforma (pixel, crm, checkout...) e de como adicionar um tipo que grava tabelas próprias, com o módulo em processor/platform_types, as tabelas via Alembic e os testes. Use quando o aluno pedir para gravar no banco os dados de um novo tipo de plataforma.
---

# Escalar para novos tipos de plataforma

Este guia é para quem, junto com um agente de código, quer que o ed-arch passe a
**gravar** os dados de um novo tipo de plataforma (um CRM, um checkout, uma
plataforma de anúncios) além dos eventos que ele já grava. Ele explica como o
software está dividido para crescer sem que nenhum arquivo vire um monstro, e
dá o passo a passo e um checklist que o agente pode seguir.

Para **normalizar** uma plataforma nova (transformar o payload bruto em
eventos), siga antes o guia [`normalize-crm`](../normalize-crm/SKILL.md). Este
guia começa onde aquele termina: os eventos normalizados já existem e agora
precisam ir para o banco.

## Duas perguntas diferentes: normalizar e gravar

O processor responde a duas perguntas, e cada uma tem o seu lugar:

| Pergunta | Varia por | Onde mora | Contrato |
| --- | --- | --- | --- |
| Como ler o payload desta plataforma? | **plataforma** (`sources.slug`, por exemplo `pixel`, `meu-crm`) | `processor/sources/<fonte>.py` | `normalize(receipt)` devolve a lista de `NormalizedEvent` (`lib/domain/normalized.py`) |
| Como guardar o que este tipo de plataforma tem de próprio? | **tipo de plataforma** (`sources.type`, por exemplo `crm`, `checkout`) | `processor/platform_types/<tipo>.py` | `store(connection, stored)` grava as tabelas do tipo |

Por que separar? Dois CRMs diferentes (Pipedrive e RD Station, por exemplo) têm
payloads diferentes, então cada um tem o seu módulo de normalização. Mas, depois
de normalizados, os dois guardam a mesma coisa (deals, etapas, contatos) nas
mesmas tabelas. Por isso a gravação é **por tipo**: um único módulo `crm` serve
todos os CRMs, e cada tipo é guardado do seu jeito.

## O núcleo comum: `processor/store.py`

Todo recibo, de qualquer plataforma e de qualquer tipo, passa pelo núcleo comum
(veja a docstring de `processor/store.py` e a seção "Storing events in Postgres"
de `docs/database.md`). Numa única transação ele:

1. confere o projeto (`projects`, precisa existir e estar ativo) e acha ou cria
   a fonte (`sources`), lendo o `type` dela;
2. insere os eventos em `events` com `ON CONFLICT DO NOTHING` na identidade do
   recibo, o que torna a gravação idempotente (um recibo reentregue não insere
   nada);
3. guarda cada identificador uma vez no dicionário `identifiers` (cifrado, com
   índice cego) e liga cada evento aos seus identificadores em
   `event_identifiers` (de onde sai a pessoa, `users`);
4. se o tipo da fonte tiver um módulo em `processor/platform_types`, chama o
   `store` desse módulo para cada evento **recém-inserido**, na ordem de
   `position`, na **mesma transação**.

O núcleo nunca sabe nada de um tipo específico. Ele não cresce quando um tipo
novo aparece: o tipo novo ganha o seu próprio arquivo.

## Quando o núcleo basta e quando o tipo precisa de módulo

**O núcleo basta** quando tudo o que o tipo precisa guardar cabe no evento:
nome canônico, horário, `event_properties`, `user_properties` e
identificadores. O exemplo é o **pixel**: cada page view vira uma linha em
`events` ligada aos identificadores da pessoa, e não há estado além disso. Por
isso não existe `processor/platform_types/pixel.py`, nem tabela de pixel, nem
migration. Um tipo sem módulo é gravado só pelo núcleo, sem erro.

**O tipo precisa de módulo** quando ele tem **estado** que muda ao longo do
tempo e que se consulta melhor em tabelas próprias do que em JSONB solto. Sinais:

- há entidades com id próprio na plataforma (um deal, um pedido, uma
  assinatura) que vários eventos atualizam;
- você precisa de "como está agora" (a etapa atual do deal, o status do pedido),
  não só de "o que aconteceu";
- você precisa de histórico com início e fim (quanto tempo o deal ficou em cada
  etapa).

Na dúvida, comece sem módulo: os dados ficam em `event_properties` e nada se
perde. O módulo e as tabelas podem vir depois.

## Como o processor acha o módulo do tipo

- O tipo vem da coluna `sources.type` da fonte do recibo. Uma fonte criada
  sozinha no primeiro recibo tem o tipo `unknown`, que não tem módulo. O tipo
  real é definido à mão (Passo 2).
- `processor/platform_types/__init__.py` lista a pasta **uma vez**, na
  inicialização, e monta o mapa `TYPES` (nome do módulo para função `store`). A
  regra de busca é a mesma da normalização (`processor/modules.py`): hífen vira
  sublinhado (o tipo `meta-ads` usa `meta_ads.py`), nada é importado pelo nome
  vindo do banco, módulos que começam com `_` são ajudantes privados, e um
  módulo público sem `store` impede a inicialização com `ValueError`.
- `store(connection, stored)` recebe a conexão aberta e um `StoredEvent`
  (`event_id`, `project_id`, `source_id` e `item`, o `NormalizedEvent`). O
  `event_id` é o id da linha em `events`, para as suas tabelas apontarem para o
  fato que as mudou.
- Se `store` levantar uma exceção, **o recibo inteiro é desfeito**: nenhum
  evento, identificador ou linha do tipo fica gravado, e o consumer devolve a
  mensagem para nova entrega (ou marca o recibo `failed` se o erro for
  permanente, veja a tabela da seção "Processor" de `docs/processor.md`).
- Eventos já gravados (duplicados) **não** são passados de novo, então um
  recibo reentregue não grava as tabelas do tipo duas vezes.

## Passo a passo para adicionar um tipo

### Passo 1: escolher o valor do tipo

Use letras minúsculas, dígitos e hífens, como um slug (`crm`, `checkout`,
`meta-ads`). Esse valor é o nome do módulo (com hífen virando sublinhado). Um
tipo cobre todas as plataformas que guardam a mesma coisa, então prefira um nome
genérico (`crm`), não o nome de um produto (`pipedrive`).

### Passo 2: dar o tipo às fontes

`sources.type` é texto livre, não um enum: um tipo novo não precisa de
migration. Defina o tipo de cada fonte que pertence a ele:

```sql
UPDATE sources SET type = 'crm' WHERE slug = 'meu-crm';
```

Não crie tabela de registro de tipos no banco: o mapa vem da pasta
`processor/platform_types`.

### Passo 3: criar as tabelas do tipo, só por Alembic

1. Declare as tabelas em `db/models.py`, com `id`, `created_at` e `updated_at`
   (`timestamptz`, UTC) e `info=UPDATED_AT_TRIGGER` no `Table(...)` (veja
   `db/triggers.py`). Dê a cada entidade sincronizada uma chave natural única,
   por exemplo `UNIQUE (source_id, ref_id)`, para o upsert ser idempotente, e
   uma FK `event_id -> events` nas tabelas de histórico.
2. Gere a migration com `alembic revision --autogenerate -m "..."` e valide com
   `alembic check`. Nunca escreva a migration à mão (só é permitido apagar as
   linhas de comentário `# ###`), nunca passe `--rev-id`: o id sequencial
   (`0001`, `0002`...) é dado por `migrations/env.py`. Se outra branch criou o
   mesmo número, atualize a partir de `dev` e gere a sua de novo. Os comandos
   estão em `docs/database.md`, seção "Database migrations".

### Passo 4: escrever o módulo

Crie `processor/platform_types/<tipo>.py` com docstring de módulo e uma função
`store(connection, stored)`. Regras:

- Grave **só** as tabelas do seu tipo, com SQLAlchemy Core na `connection`
  recebida. Não abra outra conexão nem faça `commit`: a transação é do núcleo.
- Seja idempotente: `INSERT ... ON CONFLICT` pela chave natural.
- Use sempre `stored.item.event.event_time` para os campos de tempo, nunca a
  hora da gravação, para que reprocessar o mesmo recibo dê o mesmo resultado.
- Eventos `unmapped` não alteram as tabelas: devolva sem gravar.
- Levante exceção quando o evento não puder ser gravado; não engula o erro.
  `ValueError` e `LookupError` (o que inclui `KeyError`) marcam o recibo como
  `failed`, sem nova entrega; qualquer outra exceção devolve o recibo para nova
  entrega. Por isso valide os campos que você lê e levante `ValueError` com uma
  mensagem que diga o que conferir, em vez de deixar escapar um `KeyError`.
- Estilo funcional (funções e objetos de módulo, sem classes com
  comportamento), sem comentários `#`, só docstrings.
- Se registrar log, declare `logger = logging.getLogger(__name__)` e registre só
  ids e contagens (`receipt_id`, `project`, `source`, `type`), nunca valores do
  payload nem dados pessoais.

Esqueleto (o nome `deals` é ilustrativo):

```python
"""Store the crm platform type: deals and their stage history, from normalized crm events."""

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from db.models import deals
from lib.domain.events import UNMAPPED
from processor.platform_types import StoredEvent


def store(connection: Connection, stored: StoredEvent) -> None:
    """Upsert the deal of one crm event by (source_id, ref_id), inside the receipt transaction."""
    event = stored.item.event
    if event.name == UNMAPPED:
        return
    properties = stored.item.event_properties
    ref_id = properties.get("deal_id")
    if not ref_id:
        raise ValueError("crm event has no deal_id; check the crm source module in processor/sources")
    title = properties.get("deal_title")
    connection.execute(
        insert(deals)
        .values(source_id=stored.source_id, ref_id=ref_id, title=title)
        .on_conflict_do_update(index_elements=[deals.c.source_id, deals.c.ref_id], set_={"title": title})
    )
```

Ajudantes usados por vários tipos ficam em `processor/platform_types/_<nome>.py`
(o `_` impede que virem um tipo). Código que mais de um **serviço** precisa vai
para `lib/` (veja `docs/development.md`, "Shared code: `lib/`").

### Passo 5: testar

1. Em `tests/processor/test_platform_types.py`, atualize
   `test_no_type_has_a_module_yet`: o mapa `TYPES` passa a ter o seu tipo.
2. Crie `tests/db/test_<tipo>_store.py` com a fixture `engine` de
   `tests/db/conftest.py` (banco descartável no Postgres do compose). Registre
   uma fonte com o seu tipo, chame `store_receipt` com eventos normalizados e
   confira as linhas das suas tabelas. Cubra pelo menos: o caso feliz, o recibo
   reentregue (nada duplicado), um evento `unmapped` (nada gravado) e uma falha
   que desfaz o recibo inteiro. Os testes de `tests/db/test_store.py` mostram o
   formato, inclusive o despacho por tipo.
3. Todo payload ou valor de teste é anonimizado: e-mails em `example.com`,
   telefones fictícios, nenhum nome ou id real, IPs só nas faixas de
   documentação, nenhum token, cookie, `fbp` ou `fbc` verdadeiros.
4. Rode `python -m pytest` (`docs/development.md`, seção "Tests").

### Passo 6: documentar e abrir o PR

Acrescente o tipo a `docs/database.md` (seção "Storing events in Postgres") e abra o PR
para a branch `dev`.

## Onde cada coisa mora

| O quê | Onde | Cresce quando |
| --- | --- | --- |
| Leitura do payload de uma plataforma | `processor/sources/<fonte>.py` | entra uma plataforma |
| Nomes canônicos de evento, tipos de identificador | `lib/domain/` | todos os serviços precisam concordar |
| Núcleo comum: projeto, fonte, eventos, identificadores | `processor/store.py` | quase nunca; nada de um tipo específico entra aqui |
| Gravação própria de um tipo | `processor/platform_types/<tipo>.py` | entra um tipo com estado |
| Regra de descoberta e busca por nome | `processor/modules.py` | nunca, para um tipo novo |
| Tabelas | `db/models.py` + `migrations/versions/` (autogenerate) | o tipo precisa de estado |
| Testes | `tests/processor/` (descoberta) e `tests/db/` (gravação) | junto com o código |

Assim cada tipo novo é **um arquivo novo**, e nenhum arquivo existente vira um
arquivo gigante.

## Próximo exemplo: o tipo `crm`

O guia [`normalize-crm`](../normalize-crm/SKILL.md), no Passo 7, sugere as
tabelas de CRM (`pipelines`, `stages`, `deals`, `contacts`,
`deal_stage_history`...) e mapeia cada campo do evento normalizado para elas.
Esse é o próximo tipo natural: `sources.type = 'crm'`, o módulo
`processor/platform_types/crm.py` e as tabelas do Passo 7 criadas pelo Passo 3
deste guia. Ele ainda **não** está implementado; peça revisão do dono do
projeto antes de criar as tabelas.

## Checklist para o agente de código

- [ ] Os eventos do tipo já são normalizados por um módulo em `processor/sources/` (guia `normalize-crm`).
- [ ] O tipo realmente tem estado próprio; se não tiver, o núcleo basta e nada é criado (como o pixel).
- [ ] Valor do tipo em minúsculas com hífens, genérico; `sources.type` das fontes atualizado, sem tabela de registro.
- [ ] Tabelas em `db/models.py` com `created_at`, `updated_at` e `info=UPDATED_AT_TRIGGER`; migration gerada por `alembic revision --autogenerate`, sem `--rev-id`, validada com `alembic check`.
- [ ] `processor/platform_types/<tipo>.py` com docstring e `store(connection, stored)`, idempotente, usando `event_time`, ignorando `unmapped`, sem commit, sem `#`, sem logar valores.
- [ ] Nada específico do tipo em `processor/store.py`; ajudantes compartilhados em `_<nome>.py`.
- [ ] `test_no_type_has_a_module_yet` atualizado e `tests/db/test_<tipo>_store.py` cobrindo caso feliz, reentrega, `unmapped` e rollback, com dados anonimizados.
- [ ] `python -m pytest` passando; documentação em `docs/` atualizada; PR para `dev`.
