#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
alembic upgrade head
alembic check
