"""Managed process stays alive as the host for its declarative exported capabilities."""
import time
from aios.sdk.client import Client

client = Client.from_env()
client.call("storage.put", {"key": "startup", "value": {"message": "managed process started"}})
while True:
    time.sleep(1)
