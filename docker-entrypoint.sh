#!/bin/bash

# don't start on an out of date schema: Docker restarts us to try again
set -e

alembic upgrade head
exec beacon serve
