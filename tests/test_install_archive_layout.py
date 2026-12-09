"""Exercise the installer layout field without running its service menu."""

import re
import subprocess
import unittest
from pathlib import Path


class InstallArchiveLayoutTests(unittest.TestCase):
    def test_archive_menu_accepts_runtime_layouts_and_preserves_current_value(self):
        script = (Path(__file__).resolve().parents[1] / "install.sh").read_text()
        menu = re.search(r"^GROUP_ARCHIVE=\(\n.*?^\)", script, re.M | re.S)[0]
        functions = "\n".join(
            re.search(rf"^{name}\(\) \{{\n.*?^\}}", script, re.M | re.S)[0]
            for name in ("validate_field", "ask_field")
        )
        run = subprocess.run(
            ["bash", "-s"],
            input=functions + "\n" + menu + r'''
err() { printf '%s\n' "$*" >&2; }
ok() { :; }
env_get() { printf '%s' "$value"; }
env_set() { value="$2"; }
for field in "${GROUP_ARCHIVE[@]}"; do
    IFS='|' read -r key label type choices <<< "$field"
    if [ "$key" = TGVIO_ARCHIVE_LAYOUT ]; then break; fi
done
value=v2
ask_field "$key" "$label" "$type" "$choices" <<< "" || [ "$?" = 2 ] || exit 1
[ "$value" = v2 ] || exit 2
for format in clean v1 v2; do
    ask_field "$key" "$label" "$type" "$choices" <<< "$format" || exit 3
    [ "$value" = "$format" ] || exit 4
done
if ask_field "$key" "$label" "$type" "$choices" <<< "bogus"; then exit 5; fi
[ "$value" = v2 ]
''',
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
