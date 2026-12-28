PYTHON ?= python3
AGENTS ?= claude,codex,agy,pi
MODE ?= copy
FORCE ?= 0

.PHONY: build check demo install-dry-run install build-rules install-rules-dry-run install-rules clean

build:
	$(PYTHON) tools/skills_cli.py build

check:
	$(PYTHON) tools/skills_cli.py build
	$(PYTHON) tools/skills_cli.py validate
	$(PYTHON) -m unittest discover -s tests -v

demo:
	$(PYTHON) -B examples/hub-demo/demo.py

install-dry-run:
	$(PYTHON) tools/skills_cli.py install --agents $(AGENTS) --mode $(MODE) --dry-run

install:
	$(PYTHON) tools/skills_cli.py install --agents $(AGENTS) --mode $(MODE) $(if $(filter 1,$(FORCE)),--force,)

build-rules:
	$(PYTHON) tools/skills_cli.py build-rules --agents $(AGENTS)

install-rules-dry-run:
	$(PYTHON) tools/skills_cli.py install-rules --agents $(AGENTS) --dry-run

install-rules:
	$(PYTHON) tools/skills_cli.py install-rules --agents $(AGENTS) $(if $(filter 1,$(FORCE)),--force,)

clean:
	rm -rf dist
