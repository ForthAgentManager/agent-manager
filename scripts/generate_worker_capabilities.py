"""Generate a compact capability reference from this runtime and source set."""
from pathlib import Path
import hashlib
import json
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parent
names = re.findall(r'^: (ed-[^\s]+)', (root / 'scout_edit.f').read_text(), re.M)
names += ['?do', '[char]', '(bye)', '#errors']
body = ': probe\n' + '\n'.join(
    f's" {name}" (find) if drop ." {name}=yes" cr else 2drop ." {name}=no" cr then'
    for name in names) + '\n; probe bye\n'
with tempfile.TemporaryFile() as stream:
    stream.write(body.replace('\n', '\r\n').encode()); stream.seek(0)
    result = subprocess.run([str(root / 'forth.exe'), 'scout_edit'], cwd=root,
                            stdin=stream, capture_output=True, timeout=10)
if result.returncode:
    raise SystemExit(result.stdout.decode(errors='replace'))
available = {name: f'{name}=yes'.encode() in result.stdout for name in names}
hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
          for p in [root / 'forth.exe', root / 'boot.f', root / 'strings.f', root / 'scout_edit.f']}
manifest = {'version': 1, 'cell_bits': 32, 'hashes': hashes,
            'words': available, 'file_limit_bytes': 16777216,
            'string_scratch': {'slots': 8, 'bytes': 1023, 'builder_bytes': 4095},
            'eol_codes': {'none': 0, 'lf': 1, 'crlf': 2, 'cr': 3, 'mixed': 4}}
(root / 'worker-capabilities.json').write_bytes((json.dumps(manifest, indent=2) + '\n').encode())
print(json.dumps(available))
