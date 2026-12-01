"""Backend server: the thing being load balanced.

Endpoints
    GET /home       -> {"message": "Hello from Server: <id>", "status": "successful"}
    GET /heartbeat  -> 200, empty body (used by the balancer's health checks)

Environment
    SERVER_ID   identifier shown in responses (default: hostname)
    PORT / --port   listen port for ``python app.py`` (default 5000)
    HOST / --host   listen address for ``python app.py`` (default 0.0.0.0)
"""
import os
import socket

from flask import Flask, jsonify, request

SERVER_ID = os.environ.get("SERVER_ID") or socket.gethostname()

app = Flask(__name__)


@app.get("/home")
def home():
    resp = jsonify(message=f"Hello from Server: {SERVER_ID}", status="successful")
    resp.headers["X-Server-Id"] = SERVER_ID
    return resp


@app.get("/heartbeat")
def heartbeat():
    return "", 200


@app.errorhandler(404)
def not_found(_):
    return (
        jsonify(
            message=f"<Error> '{request.path}' endpoint does not exist in server replicas",
            status="failure",
        ),
        404,
    )


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "5000")))
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    args = ap.parse_args()
    app.run(host=args.host, port=args.port, threaded=True)
