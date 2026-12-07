PYTHON ?= python
MAC_ARCH ?= x86_64

.PHONY: build deps build-macos build-macos-intel build-macos-universal

build: deps
	powershell.exe -NoProfile -ExecutionPolicy Bypass -File build-windows.ps1 -Python "$(PYTHON)"

deps:
	"$(PYTHON)" -m pip install -r requirements-windows.txt

build-macos:
	./macos/build-macos.sh "$(MAC_ARCH)"

build-macos-intel:
	./macos/build-macos.sh x86_64

build-macos-universal:
	./macos/build-macos.sh universal2
