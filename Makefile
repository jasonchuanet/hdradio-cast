.PHONY: check test install editable

check:
	python3 -m compileall -q src tests
	PYTHONPATH=src python3 -m unittest discover -s tests -v

test:
	PYTHONPATH=src python3 -m unittest discover -s tests -v

install:
	python3 -m pip install .

editable:
	python3 -m pip install -e .

