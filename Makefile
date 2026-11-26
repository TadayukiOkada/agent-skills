PYTHON ?= python3
AGENTS ?= claude,codex,agy
MODE ?= copy
FORCE ?= 0

.PHONY: build check install-dry-run install clean

build:
	$(PYTHON) tools/skills_cli.py build

check:
	$(PYTHON) tools/skills_cli.py build
	$(PYTHON) tools/skills_cli.py validate
	$(PYTHON) -m unittest discover -s tests -v

install-dry-run:
	$(PYTHON) tools/skills_cli.py install --agents $(AGENTS) --mode $(MODE) --dry-run

install:
	$(PYTHON) tools/skills_cli.py install --agents $(AGENTS) --mode $(MODE) $(if $(filter 1,$(FORCE)),--force,)

clean:
	rm -rf dist
