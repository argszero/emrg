"""Entry point for EMRG client: python -m emrg.client"""
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
from emrg.client.app import run_client

# No local configuration is created here: the daemon is the only reader and writer of it,
# and it reads the configuration service (design 2026-12-12 §01).
run_client()
