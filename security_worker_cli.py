"""Start the dedicated on-prem security scanner worker."""
import logging

from security.worker_daemon import run_worker_forever


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_worker_forever()
