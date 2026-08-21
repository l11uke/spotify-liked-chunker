#!/bin/bash
cd "$(dirname "$0")"
set -a
source .env
set +a
/usr/bin/python3 chunk.py
