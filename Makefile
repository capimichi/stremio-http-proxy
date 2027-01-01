# Local quality gates. Standard: ~/.local/share/code-standards/
#   make check        full run: pre-commit hooks then pre-push hooks
#   make check-fast   staged-file hooks only (what pre-commit runs)
#   make hooks        install git hooks (pre-commit + pre-push)

.PHONY: check check-fast hooks

check:
	pre-commit run --all-files --hook-stage pre-commit
	pre-commit run --all-files --hook-stage pre-push

check-fast:
	pre-commit run --all-files --hook-stage pre-commit

hooks:
	pre-commit install
	pre-commit install --hook-type pre-push
