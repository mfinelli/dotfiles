set dotenv-load := false
set ignore-comments := true

[private]
default:
    @just --list

# runs pytest
test:
  python3 -m pytest -v tests
