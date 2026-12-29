set dotenv-load := false
set ignore-comments

[private]
default:
    @just --list

# runs formatting steps
fmt:
    shfmt -s -i 2 -ci -sr -w go vault wvault
    find . -name '*.bash' -print0 | xargs -0 shfmt -s -i 2 -ci -sr -w
    find . -name '*.sh' -print0 | xargs -0 shfmt -s -i 2 -ci -sr -w
    find . \( -name '*.yaml' -o -name '*.yml' \) -print0 | xargs -0 prettier -w
    find . -name '*.py' -print0 | xargs -0 yapf -i

# runs pytest
test:
    python3 -m pytest -v tests
