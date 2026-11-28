"""Retrieval: the read side of search (BLUEPRINT §6.2, ADR 003).

* ``officemates.retrieval.scope``: ``RetrievalScope`` (whose index a query may read) and
  ``SearchFilters`` (the only filters a caller may add).
* ``officemates.retrieval.search``: ``search()``, scoped semantic search with every match
  double-checked in MySQL.

Import from the submodules. This package imports nothing itself, because the vector
index module needs the scope type and must not pull ``search`` in with it.
"""
