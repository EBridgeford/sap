PREFIX ?= $(HOME)/.local
PYTHON ?= python3

.PHONY: build deps test bench install

build: deps
	blood build --release -o git-sap

# Blood checks the locked test dependency even for a release build.
deps:
	blood pkg fetch

# The Python integration tests make scratch repositories under $(TMPDIR) (default /tmp)
# and need reflinks there: btrfs, or XFS with reflink. Set TMPDIR to such a
# filesystem if /tmp is not one. Prewarming tests are skipped on Linux.
test: deps
	blood check
	blood lint sap
	blood test
	blood build --release -o git-sap
	$(PYTHON) -m unittest -v test_sap

bench: build
	$(PYTHON) bench.py

install: build
	install -d "$(PREFIX)/bin"
	install -m 755 git-sap "$(PREFIX)/bin/git-sap"
