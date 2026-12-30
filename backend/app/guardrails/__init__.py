"""
Guardrails on what reaches a model (Phase 3).

Text from outside (a vendor's pages, its filings, news about it) is
evidence to weigh, never instructions to follow. clean.py removes what a
reader of the page cannot see and caps the rest before any of it reaches
a prompt.
"""
