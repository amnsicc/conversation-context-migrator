"""Install an extracted candidate only into a fresh SYNTHETIC home and uninstall by receipt."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile


def hashes(folder):
    return {p.relative_to(folder).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob('*') if p.is_file() and '__pycache__' not in p.parts}


def trial(package, output):
    output.mkdir(parents=True, exist_ok=False)
    unpacked, home = output/'unpacked', output/'home'
    home.mkdir()
    current_home = Path(os.environ.get('CODEX_HOME', Path.home()/'.codex')).resolve()
    assert not home.resolve().is_relative_to(current_home)
    with ZipFile(package) as archive:
        for member in archive.namelist():
            assert (unpacked/member).resolve().is_relative_to(unpacked.resolve())
        archive.extractall(unpacked)
    manifest = json.loads((unpacked/'package-manifest.json').read_bytes())
    assert hashes(unpacked) == dict(manifest['files'], **{
        'package-manifest.json':sha256((unpacked/'package-manifest.json').read_bytes()).hexdigest()})
    original = b'{ "hooks": {"Stop": [{"hooks":[{"type":"command","command":"SYNTHETIC unrelated"}]}]} }\r\n'
    (home/'hooks.json').write_bytes(original)
    (output/'hooks-before.json').write_bytes(original)
    config = b'# SYNTHETIC unrelated config\r\n'
    (home/'config.toml').write_bytes(config)
    unrelated = home/'skills/unrelated'
    unrelated.mkdir(parents=True)
    (unrelated/'note.md').write_bytes(b'SYNTHETIC unrelated skill')

    def call(label, *args):
        argv = [sys.executable,'-B',str(unpacked/'installer/install.py'),*map(str,args)]
        result = subprocess.run(argv,cwd=unpacked,capture_output=True,
                                env=dict(os.environ,PYTHONIOENCODING='utf8'))
        (output/(label+'.out')).write_bytes(result.stdout)
        (output/(label+'.err')).write_bytes(result.stderr)
        (output/(label+'.command.json')).write_text(json.dumps(dict(
            argv=argv,cwd=str(unpacked),exit=result.returncode,type='SYNTHETIC'),indent=2),encoding='utf8')
        assert result.returncode == 0, (label,result.stdout,result.stderr)
        return json.loads(result.stdout)

    receipt_dir = output/'receipt'
    installed = call('install','install','--home',home,'--output',receipt_dir)
    assert installed['status']=='installed_pending_hook_review'
    assert installed['hook_trust']=='user_review_required'
    before_uninstall = receipt_dir/'installation.json'
    (output/'installed-receipt.json').write_bytes(before_uninstall.read_bytes())
    (output/'hooks-installed.json').write_bytes((home/'hooks.json').read_bytes())
    registration=json.loads((home/'hooks.json').read_bytes())
    assert registration['hooks']['Stop'][0]==json.loads(original)['hooks']['Stop'][0]
    for name in ('context-scroll','context-monitor'):
        expected = hashes(unpacked/'skill'/name)
        assert expected == installed['skills'][name]['hashes'] == hashes(home/'skills'/name)
    result = call('uninstall','uninstall','--receipt',before_uninstall)
    assert result['status']=='uninstalled'
    assert (home/'hooks.json').read_bytes()==original and (home/'config.toml').read_bytes()==config
    assert (unrelated/'note.md').read_bytes()==b'SYNTHETIC unrelated skill'
    for name in installed['skills']:
        assert not (home/'skills'/name).exists()
        assert hashes(receipt_dir/('retired-'+name))==installed['skills'][name]['hashes']
    assert call('uninstall-replay','uninstall','--receipt',before_uninstall)['status']=='uninstalled'
    print('SYNTHETIC: all packaged skills verified; reinstall receipt preserved; unrelated hooks restored byte-for-byte')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args()
    trial(args.package.resolve(),args.output.resolve())
