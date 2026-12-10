UV ?= uv
DIRECTORY ?= /mnt/ms/RAW
SETTINGS ?= $(CURDIR)/src/tickytickertextual/defaults.toml
LOCK_FILE ?= /tmp/tickyticker/tickytickertextual.lock
PRODUCTION ?= 0
HOST ?= 0.0.0.0
PORT ?= 8000
PUBLIC_URL ?=

.PHONY: venv sync test run web testserve

sync:
	$(UV) sync --extra dev

test:
	$(UV) run pytest -q

run:
	$(UV) run tickytickertextual $(DIRECTORY) --settings $(SETTINGS) --lock-file $(LOCK_FILE) $(if $(filter 1,$(PRODUCTION)),--production,)

web:
	tickytickertextual-web $(DIRECTORY) --settings $(SETTINGS) --lock-file $(LOCK_FILE) --host $(HOST) --port $(PORT) $(if $(PUBLIC_URL),--public-url $(PUBLIC_URL),) $(if $(filter 1,$(PRODUCTION)),--production,)

# The non-terminal web UI (webui2). Paths and the idle timeout come from
# webui2/config.toml; WEBUI2_PORT overrides the port for a quick try.
WEBUI2_PYTHON ?= /root/tickyticker/vwebui/bin/python3
WEBUI2_PORT ?= 8600

testserve:
	$(WEBUI2_PYTHON) $(CURDIR)/webui2/server.py --port $(WEBUI2_PORT)
