#!/usr/bin/env python3
"""src/yt.py + src/page.html -> yt.py, the one file the phone downloads."""
from pathlib import Path
here = Path(__file__).parent
code, page = (here / "src/yt.py").read_text(), (here / "src/page.html").read_text()
assert '"""' not in page and not page.rstrip().endswith("\\")
assert code.count('r"""@@PAGE@@"""') == 1
(here / "yt.py").write_text(code.replace('r"""@@PAGE@@"""', 'r"""' + page + '"""'))
