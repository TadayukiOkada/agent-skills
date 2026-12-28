PYTHON ?= python3
# Empty means: every skill, for the agents that have a configuration folder in your home.
AGENTS ?=
SKILLS ?=
MODE ?=
ADOPT ?= 0
FORCE ?= 0
agents_arg = $(if $(AGENTS),--agents $(AGENTS))
install_args = $(agents_arg) $(if $(SKILLS),--skills $(SKILLS)) $(if $(MODE),--mode $(MODE)) $(if $(filter 1,$(FORCE)),--force)
sources_args = --all-sources $(install_args) $(if $(filter 1,$(ADOPT)),--adopt)
rules_args = $(agents_arg) $(if $(filter 1,$(FORCE)),--force)

.PHONY: build check smoke-public demo install-dry-run install list plan install-all build-rules install-rules-dry-run install-rules clean

build:
	$(PYTHON) tools/skills_cli.py build

check:
	$(PYTHON) tools/skills_cli.py build
	$(PYTHON) tools/skills_cli.py validate
	$(PYTHON) -m unittest discover -s tests -v

# The same checks on a clean export of the last commit. PYTHONS="python3.10 python3.12" for several.
PYTHONS ?= $(PYTHON)
smoke-public:
	$(PYTHON) tools/smoke_public.py $(foreach p,$(PYTHONS),--python $(p))

demo:
	$(PYTHON) -B examples/hub-demo/demo.py

install-dry-run:
	$(PYTHON) tools/skills_cli.py install $(install_args) --dry-run

install:
	$(PYTHON) tools/skills_cli.py install $(install_args)

list:
	$(PYTHON) tools/skills_cli.py list --all-sources

plan:
	$(PYTHON) tools/skills_cli.py install $(sources_args) --dry-run

install-all:
	$(PYTHON) tools/skills_cli.py install $(sources_args)

build-rules:
	$(PYTHON) tools/skills_cli.py build-rules $(agents_arg)

install-rules-dry-run:
	$(PYTHON) tools/skills_cli.py install-rules $(rules_args) --dry-run

install-rules:
	$(PYTHON) tools/skills_cli.py install-rules $(rules_args)

# Leaves dist-linked/ alone: MODE=symlink installs point into it.
clean:
	rm -rf dist
