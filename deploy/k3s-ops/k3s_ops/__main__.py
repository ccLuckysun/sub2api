import sys

sys.dont_write_bytecode = True

from .cli import main

sys.exit(main())
