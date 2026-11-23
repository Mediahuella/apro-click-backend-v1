#!/bin/bash
# Arranque de la Lambda vía AWS Lambda Web Adapter (AWS_LAMBDA_EXEC_WRAPPER=/opt/bootstrap):
# el adaptador lanza este script y reenvía cada request HTTP a uvicorn en el puerto 8080.
# /opt/python = layer de requirements (el runtime no lo agrega al PYTHONPATH
# cuando el handler no es Python).
export PYTHONPATH="/opt/python:${LAMBDA_TASK_ROOT}:${PYTHONPATH}"
exec python -m uvicorn handlers.app:app --host 127.0.0.1 --port "${AWS_LWA_PORT:-8080}" \
  --app-dir "${LAMBDA_TASK_ROOT}" --no-access-log --log-level warning
