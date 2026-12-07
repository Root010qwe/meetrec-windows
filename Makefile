PYTHON ?= python

.PHONY: build deps

build: deps
	powershell.exe -NoProfile -ExecutionPolicy Bypass -File build-windows.ps1 -Python "$(PYTHON)"

deps:
	"$(PYTHON)" -m pip install -r requirements-windows.txt
