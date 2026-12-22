PYTHON ?= python3
CXX ?= clang++
PY_INC := $(shell $(PYTHON) -c "import os, sys, sysconfig; cands=[sysconfig.get_path('include'), os.path.join(sys.base_prefix,'Headers'), sysconfig.get_config_var('INCLUDEPY')]; print(next((p for p in cands if p and os.path.exists(os.path.join(p,'Python.h'))), cands[0]))")
EXT_SUFFIX := $(shell $(PYTHON) -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX') or '.so')")
UNAME_S := $(shell uname -s)

ifeq ($(UNAME_S),Darwin)
  SHARED_FLAGS := -shared -fPIC -undefined dynamic_lookup
else
  SHARED_FLAGS := -shared -fPIC
endif

OPT_FLAGS ?= -O2
ifeq ($(SANITIZE),1)
  SAN_FLAGS := -fsanitize=address,undefined -fno-omit-frame-pointer -g
else
  SAN_FLAGS :=
endif

CXXFLAGS := -std=c++20 $(OPT_FLAGS) -Wall -Wextra -Icore/include $(SAN_FLAGS)

CORE_SRCS := \
  core/src/types.cpp \
  core/src/ledger.cpp \
  core/src/book.cpp \
  core/src/matching.cpp \
  core/src/task.cpp \
  core/src/engine.cpp

CORE_EXT := src/tokenx/_core$(EXT_SUFFIX)
TEST_CORE_EXT := src/tokenx/_core_tests$(EXT_SUFFIX)

.PHONY: all bootstrap build test-core test demo e2e bench export-openapi clean doctor paper test-live-local live-smoke

all: build

bootstrap: build export-openapi
	@echo "Bootstrap complete. Native C++20 extension built at $(CORE_EXT)."

build: $(CORE_EXT)

$(CORE_EXT): $(CORE_SRCS) core/bindings/module.cpp core/include/tokenx/*.hpp
	@mkdir -p src/tokenx
	$(CXX) $(CXXFLAGS) $(SHARED_FLAGS) -I"$(PY_INC)" $(CORE_SRCS) core/bindings/module.cpp -o "$(CORE_EXT)"

$(TEST_CORE_EXT): $(CORE_SRCS) core/tests/test_core.cpp core/include/tokenx/*.hpp
	@mkdir -p src/tokenx
	$(CXX) $(CXXFLAGS) -DTOKENX_PY_TEST_RUNNER $(SHARED_FLAGS) -I"$(PY_INC)" $(CORE_SRCS) core/tests/test_core.cpp -o "$(TEST_CORE_EXT)"

test-core: $(TEST_CORE_EXT) $(CORE_EXT)
	PYTHONPATH=src $(PYTHON) -m unittest tests/test_core_unit.py -v

test: build $(TEST_CORE_EXT)
	PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p "test_*.py" -v

export-openapi: build
	PYTHONPATH=src $(PYTHON) -m tokenx.cli export-openapi --out docs/openapi.json

demo: build
	PYTHONPATH=src $(PYTHON) -m tokenx.cli serve --scenario classroom --seed 42 --host 127.0.0.1 --port 8000

doctor paper live-smoke: build
	@PYTHONPATH=src $(PYTHON) -m tokenx.cli $@

.PHONY: market-demo paper-market test-market market-check inventory-check
market-demo paper-market: build
	@PYTHONPATH=src $(PYTHON) -m tokenx.cli $@ $(if $(RUN_ID),--run-id "$(RUN_ID)") $(if $(filter 1,$(AUTONOMOUS)),--autonomous) $(if $(PORT),--port "$(PORT)")

test-market: build
	PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p "test_market*.py" -v

market-check: build
	PYTHONPATH=src:tests $(PYTHON) -m unittest test_market.MarketTest.test_classroom -v

inventory-check: build
	PYTHONPATH=src:tests $(PYTHON) -m unittest test_inventory.InventoryTest.test_four_paths -v

test-live-local: build
	PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p "test_live*.py" -v

e2e: build
	PYTHONPATH=src $(PYTHON) -m unittest tests/test_api_ws_e2e.py -v

bench: build
	PYTHONPATH=src $(PYTHON) tests/bench.py

clean:
	rm -f src/tokenx/_core*.so src/tokenx/_core*.dylib
	rm -rf build/
