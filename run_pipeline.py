"""Run the contract metadata pipeline. Usage: python run_pipeline.py --help"""
import sys

from contract_pipeline.cli import main

if __name__ == "__main__":
    sys.exit(main())
