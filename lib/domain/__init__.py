"""Domain definitions shared by more than one service: standard library only.

- lib.domain.identifiers: the identifier types, whether each is hard, and how
  each value is normalized and validated.
- lib.domain.events: the catalog of canonical event names and the reserved
  UNMAPPED name.
- lib.domain.normalized: the frozen data containers of a normalized event, the
  contract between normalization (the processor) and every downstream service.

Nothing here belongs to a single service: how one platform's payload is read
lives in processor/sources, and storage lives in db.
"""
