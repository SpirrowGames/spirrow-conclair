"""Relay eligibility policy, shared by the relay routes and the request-state service.

Lives in the service layer so ``services.open_request_state`` does not import
an API route module; ``api.relay`` re-exports it unchanged.
"""

from __future__ import annotations

#: Personas the relay may act for. Exact match, no normalisation
#: (ADR-2026-05-29-11 is about partition keys; a relay persona is compared
#: verbatim so ``bohr`` is not ``Bohr``).
RELAY_PERSONAS: frozenset[str] = frozenset({"Bohr"})
