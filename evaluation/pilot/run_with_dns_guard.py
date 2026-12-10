"""Evaluation-only wrapper: resume an extractor batch, stopping on network loss (#518).

Before every single extraction it resolves the LLM host. If resolution fails,
the process stops (SystemExit, not recorded as an attempt) so that no slot
consumes an attempt while this host is offline. The runner, the extractor and
the batch semantics are unchanged (``run_extractor_batch.execute``).

Usage: python run_with_dns_guard.py <batch_id> [--retry-failures]
"""
import socket
import sys
from urllib.parse import urlparse

import run_extractor as rx
import run_extractor_batch as rb


def main() -> int:
    batch_id = sys.argv[1]
    extractor = rx.production_extractor(None)
    from django.conf import settings  # configured by production_extractor

    # LLM host from the local configuration (integreat-chat.ini, LiteLLM SERVER).
    host = urlparse(settings.LLM_SERVER).hostname or settings.LLM_SERVER
    original = rx.run_extractor

    def guarded(*args, **kwargs):
        try:
            socket.getaddrinfo(host, 443)
        except OSError as exc:
            raise SystemExit(f"network guard: cannot resolve {host} ({exc}); stopped before the request")
        return original(*args, **kwargs)

    rb.rx.run_extractor = guarded
    batch = rx.DEFAULT_DATASET / "runs" / "batches" / batch_id
    counts = rb.execute(batch, rx.DEFAULT_DATASET, extractor, None,
                        retry_failures="--retry-failures" in sys.argv,
                        log=lambda m: print(m, flush=True))
    print("Counts:", counts, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
