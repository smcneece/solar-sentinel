#!/usr/bin/with-contenv bashio

export LOG_LEVEL="$(bashio::config 'log_level')"

python3 /app/main.py
