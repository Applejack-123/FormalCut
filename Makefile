PYTHON ?= python

.PHONY: experiments experiments-e1 experiments-e3 experiments-e4 experiments-versions

experiments:
	$(PYTHON) -B experiments/run_experiments.py

experiments-e1:
	$(PYTHON) -B experiments/run_experiments.py --only e1

experiments-e3:
	$(PYTHON) -B experiments/run_experiments.py --only e3

experiments-e4:
	$(PYTHON) -B experiments/run_experiments.py --only e4

experiments-versions:
	$(PYTHON) -B experiments/run_experiments.py --only versions
