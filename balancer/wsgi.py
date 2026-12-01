"""gunicorn entrypoint:  gunicorn wsgi:app

Run with exactly ONE worker process (several threads is fine): the ring, health
state and counters live in this process's memory, so a second worker would
have its own, diverging copy.
"""
import logging
import os

from app import create_app

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
app = create_app()
